# Changelog

## [0.12.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.11.0...v0.12.0) (2026-12-30)


### Features

* demo mode with made-up data for the panel and the reports ([#34](https://github.com/craudinmoreira/gh-ci-pulse/issues/34)) ([5704d49](https://github.com/craudinmoreira/gh-ci-pulse/commit/5704d49bd693b63b9bff80e0cb30658b782a69fe))


### Bug Fixes

* close the history database when a command ends ([#33](https://github.com/craudinmoreira/gh-ci-pulse/issues/33)) ([a4f07c6](https://github.com/craudinmoreira/gh-ci-pulse/commit/a4f07c62512feed28337b52d642c585dcb249bd7))

## [0.11.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.10.0...v0.11.0) (2026-12-22)


### Features

* usage report with hosted vs self-hosted hours, cost and gate time per phase ([#31](https://github.com/craudinmoreira/gh-ci-pulse/issues/31)) ([e804842](https://github.com/craudinmoreira/gh-ci-pulse/commit/e8048428b75f5fa7588cbc4f834c557339504032))

## [0.10.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.9.0...v0.10.0) (2026-12-09)


### Features

* **calibrate:** rebuild the profile from the local history, and on its own when stale ([#28](https://github.com/craudinmoreira/gh-ci-pulse/issues/28)) ([33f6ab0](https://github.com/craudinmoreira/gh-ci-pulse/commit/33f6ab03c949c5318ea42fe2bd9cac5ea6c82434))


### Bug Fixes

* **eta:** keep the ETA sane when the workflow changed since the last calibration ([#27](https://github.com/craudinmoreira/gh-ci-pulse/issues/27)) ([6d74b44](https://github.com/craudinmoreira/gh-ci-pulse/commit/6d74b441141b95cf3fedeced9fa2009df9c3dd81))

## [0.9.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.8.1...v0.9.0) (2026-12-08)


### Features

* **metrics html:** pick any date range and sort the bar charts ([#25](https://github.com/craudinmoreira/gh-ci-pulse/issues/25)) ([7d9e333](https://github.com/craudinmoreira/gh-ci-pulse/commit/7d9e3338ae8a249c67ce659e20869f9caa52adbd))

## [0.8.1](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.8.0...v0.8.1) (2026-12-07)


### Bug Fixes

* say plainly when the API quota runs out and stop polling until it resets ([#23](https://github.com/craudinmoreira/gh-ci-pulse/issues/23)) ([3202933](https://github.com/craudinmoreira/gh-ci-pulse/commit/3202933c0f9253eb750d905170e9a391490e42d4))

## [0.8.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.7.1...v0.8.0) (2026-12-07)


### Features

* **metrics html:** a colour per runner and legends that filter the charts ([#21](https://github.com/craudinmoreira/gh-ci-pulse/issues/21)) ([f1130dc](https://github.com/craudinmoreira/gh-ci-pulse/commit/f1130dcd7c24171b3db64350d6fee357a6cebbcf))


### Bug Fixes

* apply every runner_strip rule to the original runner name ([#20](https://github.com/craudinmoreira/gh-ci-pulse/issues/20)) ([a569a59](https://github.com/craudinmoreira/gh-ci-pulse/commit/a569a59c7519dde6e3abd74c254789d9cf3e0dab))

## [0.7.1](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.7.0...v0.7.1) (2026-12-04)


### Bug Fixes

* ignore left/right on action items in the settings overlay ([#18](https://github.com/craudinmoreira/gh-ci-pulse/issues/18)) ([1e8b7e0](https://github.com/craudinmoreira/gh-ci-pulse/commit/1e8b7e025a9d3cb3bc7868aa9a6953dc8b6892ab)), closes [#17](https://github.com/craudinmoreira/gh-ci-pulse/issues/17)

## [0.7.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.6.0...v0.7.0) (2026-12-04)


### Features

* charts of the history in one HTML file (metrics html) ([#15](https://github.com/craudinmoreira/gh-ci-pulse/issues/15)) ([5022e87](https://github.com/craudinmoreira/gh-ci-pulse/commit/5022e87dcf92b9aa158df3180fffc3f5739c1816))

## [0.6.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.5.0...v0.6.0) (2026-12-04)


### Features

* compact layout for narrow terminals ([#11](https://github.com/craudinmoreira/gh-ci-pulse/issues/11)) ([c3890b4](https://github.com/craudinmoreira/gh-ci-pulse/commit/c3890b457817a5d3677a06bb6e6679750be086f1))
* settings overlay in the live panel ([#12](https://github.com/craudinmoreira/gh-ci-pulse/issues/12)) ([27b6fb5](https://github.com/craudinmoreira/gh-ci-pulse/commit/27b6fb5a8814ed8419f029da48c0c7581bc8f8fa))


### Bug Fixes

* stop the panel from flickering while scrolling ([#10](https://github.com/craudinmoreira/gh-ci-pulse/issues/10)) ([9abaa1e](https://github.com/craudinmoreira/gh-ci-pulse/commit/9abaa1ed415adf5f081901bd3dba9a4480366589))

## [0.5.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.4.0...v0.5.0) (2026-12-02)


### Features

* scroll the live panel when the runs do not fit ([#5](https://github.com/craudinmoreira/gh-ci-pulse/issues/5)) ([1798d61](https://github.com/craudinmoreira/gh-ci-pulse/commit/1798d61a709ddeb1f161bdc7c96e0fa75fbe2c87))
* show runs side by side on wide terminals ([#6](https://github.com/craudinmoreira/gh-ci-pulse/issues/6)) ([8091d98](https://github.com/craudinmoreira/gh-ci-pulse/commit/8091d98f942a2b98585cce79f10e25ee7ae39ef3))

## [0.4.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.3.0...v0.4.0) (2026-12-02)


### Features

* build the configuration on first run when none exists ([#4](https://github.com/craudinmoreira/gh-ci-pulse/issues/4)) ([dace4ef](https://github.com/craudinmoreira/gh-ci-pulse/commit/dace4ef0196e4df59cd20c6cc0293ed6180f8865))

## [0.3.0](https://github.com/craudinmoreira/gh-ci-pulse/compare/v0.2.0...v0.3.0) (2026-12-02)


### Features

* show PR merge status and filter blocked PRs ([f27c802](https://github.com/craudinmoreira/gh-ci-pulse/commit/f27c802c5c93d7a8e1f8d1fa308458cd69d8151d))
