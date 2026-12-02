import logging
from typing import Any

from langchain_core.messages import AIMessage
from langchain_core.output_parsers.openai_tools import PydanticToolsParser
from langchain_core.runnables import Runnable, RunnableLambda
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from app.config import config
from app.core.languages import language_line
from app.core.litellm_client import create_litellm_chat_model, model_base_name
from app.core.prompt_utils import build_context_section
from app.models.finding_db import FindingDB
from app.types import TaskCache

logger = logging.getLogger(__name__)


class FindingEvaluation(BaseModel):
    """Single finding evaluation result."""

    finding_id: str = Field(description="ID/title of the evaluated finding")
    is_valid: bool = Field(description="Whether the finding represents a valid security issue")
    severity: str = Field(description="Severity level: High, Medium, Low, or Info")
    comment: str = Field(description="Brief explanation of the evaluation (2-3 sentences maximum)")


class EvaluationResult(BaseModel):
    """Evaluation result."""

    results: list[FindingEvaluation] = Field(description="List of evaluation results")


def get_evaluation_config() -> dict[str, Any]:
    """
    Get the evaluation model configuration from environment variables.

    Returns:
        Dictionary with model configuration parameters
    """
    return {
        "model_name": config.evaluation_model,
        "max_tokens": config.evaluation_max_tokens,
        "temperature": config.evaluation_temperature,
    }


# Model name prefixes (without the LiteLLM provider prefix) that do not accept a temperature
# override (extended thinking).
_TEMPERATURE_INCOMPATIBLE_PREFIXES = ("claude-opus-4", "claude-opus-5")

# The evaluation arrives as a call to this tool, which the model may choose not to make:
# claude-opus-5 does not accept a forced tool choice, and the LiteLLM deployment does not allow
# its structured outputs (json_schema), so the tool is offered with tool_choice="auto" and the
# prompt asks for exactly one call. tests/live/test_litellm_structured_output.py checks it.
EVALUATION_TOOL_NAME = EvaluationResult.__name__

# How much of a plain-text reply, given instead of the tool call, the parsing error quotes.
_TEXT_REPLY_EXCERPT_CHARS = 500


def create_evaluation_model(
    model_name: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    api_key: str | None = None,
) -> ChatOpenAI:
    """
    Create the evaluation model served by the LiteLLM proxy, from parameters or the environment.

    Args:
        model_name: Optional LiteLLM model key override
        max_tokens: Optional max tokens override
        temperature: Optional temperature override; ignored (with a warning) for
            models in _TEMPERATURE_INCOMPATIBLE_PREFIXES (extended thinking).
        api_key: Optional LiteLLM API key override

    Returns:
        Configured ChatOpenAI instance pointed at the LiteLLM server

    Raises:
        ValueError: If the LiteLLM server URL or API key is not configured.
    """
    evaluation_config = get_evaluation_config()

    if model_name:
        evaluation_config["model_name"] = model_name
    if max_tokens:
        evaluation_config["max_tokens"] = max_tokens
    if temperature is not None:
        evaluation_config["temperature"] = temperature

    model = evaluation_config["model_name"]
    effective_temperature = evaluation_config["temperature"]
    if effective_temperature is not None and model_base_name(model).startswith(
        _TEMPERATURE_INCOMPATIBLE_PREFIXES
    ):
        logger.warning(
            "Ignoring temperature=%s for model '%s' (extended-thinking models require the default temperature).",
            effective_temperature,
            model,
        )
        effective_temperature = None

    return create_litellm_chat_model(
        model=model,
        max_tokens=evaluation_config["max_tokens"],
        temperature=effective_temperature,
        api_key=api_key,
    )


def create_structured_evaluation_model(model: ChatOpenAI | None = None) -> Runnable:
    """
    Create the evaluation model with structured output for finding evaluation.

    The model is offered the EvaluationResult tool with tool_choice="auto" (see
    EVALUATION_TOOL_NAME) and its first call to it is parsed.

    Args:
        model: Optional ChatOpenAI model (created from environment if not provided)

    Returns:
        Runnable taking the prompt; its reply is a dict with the `raw` message, the `parsed`
        EvaluationResult (None when the reply has no usable call) and the `parsing_error`
    """
    if not model:
        model = create_evaluation_model()

    model_with_tool = model.bind_tools([EvaluationResult], tool_choice="auto")
    parser = PydanticToolsParser(tools=[EvaluationResult], first_tool_only=True)

    async def invoke(prompt: str) -> dict[str, Any]:
        # The raw reply is kept, so a reply that fails to parse (cut off at max_tokens, refused,
        # or plain text instead of the call) is reported with its finish_reason.
        raw = await model_with_tool.ainvoke(prompt)
        try:
            parsed = parser.invoke(raw)
        except Exception as e:
            return {"raw": raw, "parsed": None, "parsing_error": e}
        if not isinstance(parsed, EvaluationResult):
            text = raw.text if isinstance(raw, AIMessage) else str(raw)
            error = ValueError(
                f"The reply did not call the {EVALUATION_TOOL_NAME} tool; it starts with: "
                f"{text[:_TEXT_REPLY_EXCERPT_CHARS]!r}"
            )
            return {"raw": raw, "parsed": None, "parsing_error": error}
        return {"raw": raw, "parsed": parsed, "parsing_error": None}

    return RunnableLambda(invoke)


async def evaluate_findings_structured(
    model_with_structured_output: Any,
    findings_batch: list[FindingDB],
    task_cache: TaskCache,
    related_findings: bool = False,
) -> EvaluationResult:
    """
    Evaluate a batch of findings using structured output with different prompts based on batch type.

    Args:
        model_with_structured_output: Model configured with structured output
        findings_batch: List of findings to evaluate
        task_cache: Task context containing the project's files and documentation
        related_findings: Whether the findings are related to each other

    Returns:
        Structured evaluation result with guaranteed format

    Raises:
        ValueError: If the reply could not be parsed into an EvaluationResult.
    """

    if related_findings:
        prompt = _get_related_findings_prompt(findings_batch, task_cache)
    else:
        prompt = _get_individual_findings_prompt(findings_batch, task_cache)

    response = await model_with_structured_output.ainvoke(prompt)
    parsed = response["parsed"]
    if parsed is None:
        metadata = getattr(response["raw"], "response_metadata", {})
        raise ValueError(
            f"No usable evaluation (finish_reason={metadata.get('finish_reason')}): "
            f"{response['parsing_error']}"
        )
    return parsed


def _get_related_findings_prompt(findings_batch: list[FindingDB], task_cache: TaskCache) -> str:
    """Generate prompt for evaluating related/duplicate findings as a group."""

    # Build context section
    context_section = build_context_section(task_cache)
    languages = language_line(
        (path for finding in findings_batch for path in finding.file_paths), task_cache.languages
    )

    return f"""
You are a security expert tasked with evaluating a batch of RELATED findings that refer to the same underlying vulnerability in the project's code.

## BATCH CONTEXT
This batch contains multiple findings that are duplicates or variations of the same underlying security issue. They should be evaluated collectively as they represent different reports of the same vulnerability.

## EVALUATION APPROACH
Since these findings are related:
1. **Unified Assessment**: All findings should receive the same validity and severity rating
2. **Collective Analysis**: Use information from all findings to make the most comprehensive assessment
3. **Cross-Reference**: Look for complementary details across findings to build complete picture
4. **Consistency**: Apply the same evaluation criteria to all findings in the batch
5. **Context-Aware**: Use the project context above to validate technical accuracy and assess real-world impact

## EVALUATION CRITERIA

**Validity Assessment:**
- Analyze the core vulnerability described across all findings
- Determine if this represents a legitimate security issue or false positive
- Consider the technical accuracy and potential impact of the underlying issue
- **Use the project context to validate claims and assess if the vulnerability actually exists in the provided code**

**Severity Assessment:**
- **High**: High or critical impact on the project's functionality, user funds, or security with feasible exploitation
- **Medium**: Moderate impact with some prerequisites or limited scope of exploitation  
- **Low**: Minor issues with minimal impact
- **Info**: Informational findings with no impact

## ANALYSIS GUIDELINES

**Technical Assessment:**
- Evaluate the technical accuracy across all finding descriptions **against the actual project code provided**
- Assess feasibility and impact of exploitation in this project's context
- Consider mathematical correctness, logical soundness, and syntactic accuracy
- Determine exploitation difficulty and prerequisites
- **Cross-reference finding claims with the actual code implementation**

**Contextual Assessment:**
- Consider the project's intended purpose and design **based on the provided context**
- Assess if the issue contradicts intended functionality, is a false positive, or represents actual vulnerability which is applicable in this context
- Example: Pause functions disabling withdrawals is typically intentional design, not a bug
- **Use the documentation and Q&A responses to understand intended behavior**

## RETURN FORMAT
Submit the evaluation by calling the `{EVALUATION_TOOL_NAME}` tool exactly once, with arguments of
the following structure. Do not answer in plain text; the tool call is the only answer read:
```json
{{
    "results": [
        {{
            "finding_id": "Finding ID",
            "is_valid": true/false,
            "severity": "High/Medium/Low/Info", 
            "comment": "Explanation focusing on the shared vulnerability"
        }}
    ]
}}
```

## PROJECT CONTEXT
{context_section}

## FINDINGS TO ANALYZE
{languages}
{[finding.dump() for finding in findings_batch]}

## EVALUATION INSTRUCTIONS
1. **Identify Core Issue**: Determine the underlying vulnerability these findings share
2. **Validate Against Context**: Check if the vulnerability actually exists in the provided project code
3. **Unified Evaluation**: Apply same validity and severity to all findings
4. **Comprehensive Comments**: Explain the shared vulnerability and why all findings receive the same rating
5. **Use Exact IDs**: Include evaluation for each finding using its exact ID

Provide one evaluation per finding, but ensure all evaluations are consistent since they refer to the same underlying issue. Base your analysis on the actual project context provided.
"""


def _get_individual_findings_prompt(findings_batch: list[FindingDB], task_cache: TaskCache) -> str:
    """Generate prompt for evaluating individual unrelated findings separately."""

    # Build context section
    context_section = build_context_section(task_cache)
    languages = language_line(
        (path for finding in findings_batch for path in finding.file_paths), task_cache.languages
    )

    return f"""
You are a security expert tasked with evaluating a batch of INDIVIDUAL findings that describe different vulnerabilities within the same project's code.

## BATCH CONTEXT
This batch contains unrelated findings that must be evaluated independently. Each finding represents a potentially different type of vulnerability or issue and should be assessed on its own merits.

## EVALUATION APPROACH
Since these findings are unrelated:
1. **Independent Assessment**: Evaluate each finding separately without influence from others
2. **Individual Context**: Consider each finding within its specific context and scope
3. **Separate Ratings**: Each finding may have different validity and severity ratings
4. **Focused Analysis**: Analyze each finding's specific claims and evidence
5. **Context-Aware**: Use the project context above to validate each finding's technical accuracy

## EVALUATION CRITERIA

**Validity Assessment:**
- Analyze the core vulnerability described in each finding
- Determine if this represents a legitimate security issue or false positive
- Consider the technical accuracy and potential impact of the underlying issue
- **Use the project context to validate claims and assess if each vulnerability actually exists in the provided code**

**Severity Assessment:**
- **High**: High or critical impact on the project's functionality, user funds, or security with feasible exploitation
- **Medium**: Moderate impact with some prerequisites or limited scope of exploitation  
- **Low**: Minor issues with minimal impact
- **Info**: Informational findings with no impact

## ANALYSIS GUIDELINES

**Technical Assessment:**
- Evaluate the technical accuracy for each finding description **against the actual project code provided**
- Assess feasibility and impact of exploitation in the project's context
- Consider mathematical correctness, logical soundness, and syntactic accuracy
- Determine exploitation difficulty and prerequisites
- **Cross-reference each finding's claims with the actual code implementation**

**Contextual Assessment:**
- Consider the project's intended purpose and design **based on the provided context**
- Assess if the finding contradicts intended functionality, is a false positive, or represents actual vulnerability which is applicable in this context
- Example: Pause functions disabling withdrawals is typically intentional design, not a bug
- **Use the documentation and Q&A responses to understand intended behavior for each specific finding**

## RETURN FORMAT
Submit the evaluation by calling the `{EVALUATION_TOOL_NAME}` tool exactly once, with arguments of
the following structure. Do not answer in plain text; the tool call is the only answer read:
```json
{{
    "results": [
        {{
            "finding_id": "Finding ID",
            "is_valid": true/false,
            "severity": "High/Medium/Low/Info",
            "comment": "Individual explanation specific to this finding"
        }}
    ]
}}
```

## PROJECT CONTEXT
{context_section}

## FINDINGS TO ANALYZE
{languages}
{[finding.dump() for finding in findings_batch]}

## EVALUATION INSTRUCTIONS
1. **Separate Analysis**: Evaluate each finding independently without cross-influence
2. **Validate Against Context**: Check if each vulnerability actually exists in the provided project code
3. **Individual Merit**: Base validity and severity solely on each finding's specific claims and the actual code context
4. **Targeted Comments**: Provide 2-3 sentences explaining the evaluation for each specific finding
5. **Use Exact IDs**: Include one evaluation per finding using its exact ID
6. **Varied Results**: It's expected and appropriate for findings to have different validity and severity ratings

Analyze each finding on its individual merits and provide separate, independent evaluations based on the actual project context provided.
"""
