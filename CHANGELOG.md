# Changelog

## [1.4.0](https://github.com/NethermindEth/agentarena-arbiter/compare/v1.3.0...v1.4.0) (2026-12-01)


### Features

* Allow timeout / retry configuration. ([740e0ca](https://github.com/NethermindEth/agentarena-arbiter/commit/740e0caa20daadfe929175f7cd0d3b3d4e1b4fda))
* Unify model access into LiteLLM. ([4b4d68b](https://github.com/NethermindEth/agentarena-arbiter/commit/4b4d68b47d8a4d9c890e2c0dd465cfc781394e9d))


### Bug Fixes

* a comment on timeouts. ([56eeca4](https://github.com/NethermindEth/agentarena-arbiter/commit/56eeca439f429e08381ef88dfb43f57ecd9c6649))
* A missing file. ([d8d76d4](https://github.com/NethermindEth/agentarena-arbiter/commit/d8d76d4c9ed07b985420fcfe67d3d97dab41ea70))
* Add more model prefixes into consideration for thinking and/or non-temperature configurability. ([f46189d](https://github.com/NethermindEth/agentarena-arbiter/commit/f46189d917d63858a724726b423d656bdeaf2a49))
* capturing errors on overflowing content. ([e9d2f88](https://github.com/NethermindEth/agentarena-arbiter/commit/e9d2f88d59d31ac0597dd0d5c59665d3152f88e0))
* default model values in .env.example. ([6d108f4](https://github.com/NethermindEth/agentarena-arbiter/commit/6d108f4c9c79353d24c6f998f73db76694ed76ac))
* ensure the raw contents are included, so the parse error can be reported if the structured output cannot be parsed (e.g. due to a cap on output tokens). ([fd2dfe2](https://github.com/NethermindEth/agentarena-arbiter/commit/fd2dfe203513c25359dbfbff79486feb76a5f4d5))
* make explicit assignment on arguments on ChatOpenAI. ([09466e1](https://github.com/NethermindEth/agentarena-arbiter/commit/09466e16efdf743c65c841ffed1b7d42af4a9542))
* make tests and docs consistent about the models to use, and adding a parameterization on the models to try. ([8e18ae0](https://github.com/NethermindEth/agentarena-arbiter/commit/8e18ae02f425671a305b81c2674c4dee92b15e4f))
* max retries to 3. ([bf789ee](https://github.com/NethermindEth/agentarena-arbiter/commit/bf789eea29751f0bf6c259899d638ed0ed299776))
* minor error fix on length-based parse error on responses. ([e14c333](https://github.com/NethermindEth/agentarena-arbiter/commit/e14c33312907592115762eb8021c93fbe9760bb0))
* not force tools anymore (suitable for Opus 5.5) and add tests. ([e8e2b62](https://github.com/NethermindEth/agentarena-arbiter/commit/e8e2b6262dfbe86aea824bd86f044881cf0ba710))
* Proper settings in .env.example. ([ba875f2](https://github.com/NethermindEth/agentarena-arbiter/commit/ba875f26ecd7c3244371575477552353fcb1f8e9))
* raise exceptions to prevent a failed processing to be committed, and fixing a comment. ([2e6a166](https://github.com/NethermindEth/agentarena-arbiter/commit/2e6a166c2c85ee714ba2d63d067f1d8b80fe4493))
* remarks on timeouts comparison between server and client, so there are no overlapping calls in the server side. ([dfcf569](https://github.com/NethermindEth/agentarena-arbiter/commit/dfcf569b9dcd7741c3a97b3426b001169cdc50a1))
* Rename some environment variables. ([c207205](https://github.com/NethermindEth/agentarena-arbiter/commit/c207205d94a0bae41d13f79c4cc2a0fe4661acbf))
* Structured output management and renaming variables. ([7228019](https://github.com/NethermindEth/agentarena-arbiter/commit/722801919293631d179ac8e6539042f227ae5f3e))
* Stuff in .env.example. ([fb73615](https://github.com/NethermindEth/agentarena-arbiter/commit/fb736150efdf4d732a4732291d96d5fe8ded10a4))
* update a default timeout and some comments. ([8496275](https://github.com/NethermindEth/agentarena-arbiter/commit/84962757cb74b59671ac649c93093a5ee890303a))

## [1.3.0](https://github.com/NethermindEth/agentarena-arbiter/compare/v1.2.1...v1.3.0) (2026-10-28)


* cut release 1.3.0 ([087615c](https://github.com/NethermindEth/agentarena-arbiter/commit/087615c8169fe9c3b3c372c8d8f02eac1a44b422))

## [1.2.1](https://github.com/NethermindEth/agentarena-arbiter/compare/v1.2.0...v1.2.1) (2026-10-23)


### Bug Fixes

* **deps:** bump OS and Python dependencies ([005f765](https://github.com/NethermindEth/agentarena-arbiter/commit/005f76578540611e43c9650d44739277a6ba3b8b))
* **deps:** bump OS and Python dependencies ([3fd8967](https://github.com/NethermindEth/agentarena-arbiter/commit/3fd896737a8ad422b8901a6b981e5a62e52b2701))

## [1.2.0](https://github.com/NethermindEth/agentarena-arbiter/compare/v1.1.0...v1.2.0) (2026-09-29)


### Features

* handle user/agent split ([f5027df](https://github.com/NethermindEth/agentarena-arbiter/commit/f5027dfbafe97ed41952de0290066eedb0bed564))

## [1.1.0](https://github.com/NethermindEth/agentarena-arbiter/compare/v1.0.1...v1.1.0) (2026-05-25)


### Features

* update config to support latest models ([75a6ede](https://github.com/NethermindEth/agentarena-arbiter/commit/75a6ede909b978281d915439a8146e89e238a11a))
* update config to support latest models ([e4c2666](https://github.com/NethermindEth/agentarena-arbiter/commit/e4c266602890757e9c97bc984fe44fa81e66fd70))

## [1.0.1](https://github.com/NethermindEth/agentarena-arbiter/compare/v1.0.0...v1.0.1) (2026-04-21)


### Bug Fixes

* Updated the trivy config in the workflow ([85234ba](https://github.com/NethermindEth/agentarena-arbiter/commit/85234ba73f82148eaf32f1fd103eec9a1172ad3d))
* Updated the trivy config in the workflow ([aa82f42](https://github.com/NethermindEth/agentarena-arbiter/commit/aa82f4288a32c5b051b0f4440809568f63dbad94))

## 1.0.0 (2026-04-21)


### Features

* Added release versioning workflow files ([01be013](https://github.com/NethermindEth/agentarena-arbiter/commit/01be013982eeb01195e9e9ef083ec4961a686495))
* Added release versioning workflow files ([f52371a](https://github.com/NethermindEth/agentarena-arbiter/commit/f52371a10b25e96a56dcccd23631743a451b91b2))
* added workflow to push image ([79ebb16](https://github.com/NethermindEth/agentarena-arbiter/commit/79ebb16e993186dac8cb673481f0dce53e9ad1b3))
* added workflow to push image on jfrog ([d937722](https://github.com/NethermindEth/agentarena-arbiter/commit/d93772246b9fbfe2546aa7892a21e6967b9a71b6))
* added workflow to push image on jfrog ([13260bc](https://github.com/NethermindEth/agentarena-arbiter/commit/13260bcebe97e6acbe015c944b80a756f07ba758))
* Added workflow to push image on Jfrog ([b0045af](https://github.com/NethermindEth/agentarena-arbiter/commit/b0045af1bb2b55e8499d2d72704b7f509ebb37e6))
* Added workflow to push image on Jfrog ([20cb15f](https://github.com/NethermindEth/agentarena-arbiter/commit/20cb15fc9baade7e1693d3454ab475b74084b03a))


### Bug Fixes

* Added the workflow file ([991787e](https://github.com/NethermindEth/agentarena-arbiter/commit/991787e62965fd63a1dffbbcdd0160b36041f523))
* Added the workflow file for staging ([4a9f0f9](https://github.com/NethermindEth/agentarena-arbiter/commit/4a9f0f9bc2d600a27fca40054ddd3e049bb87046))
* Dockerfile ([be0091e](https://github.com/NethermindEth/agentarena-arbiter/commit/be0091ec0d052b0fa17957268ee66c706215640c))
* staging workflow ([a3cada2](https://github.com/NethermindEth/agentarena-arbiter/commit/a3cada2445c003a097647718b3ab51e65c29c7e3))
* staging workflow ([cd05e66](https://github.com/NethermindEth/agentarena-arbiter/commit/cd05e66029df61789044e3213e8cdb3014c96d27))
* Updated the permissions in the workflow ([a92ba28](https://github.com/NethermindEth/agentarena-arbiter/commit/a92ba28389fe4c46e621d827dacce39f4a67a6c1))
* Updated the permissions in the workflow ([408b726](https://github.com/NethermindEth/agentarena-arbiter/commit/408b72630aa7a7a301bb35caf0f22de29bd22077))
* Updated the workflow file ([7e52e16](https://github.com/NethermindEth/agentarena-arbiter/commit/7e52e160b685b8d84660bf7ebf559b8e0938d87d))
