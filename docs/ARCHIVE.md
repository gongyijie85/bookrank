# BookRank3 工程归档

根目录 `AGENTS.md` 定义常驻规则。此处记录查找线索和历史原因，按任务读取对应小节。

## 类型检查和 ORM

- `app/models/schemas.py` 和 `app/models/new_book.py` 使用经典 SQLAlchemy 声明方式。T5（#100）期间把模型改为 `Mapped[]` 的试验出现过 150 余处构造器误报，整体迁移应单独立项。
- `.is_()`、`.desc()`、`.ilike()` 和 `db.Model` 曾触发类型误报。需要例子时查 `app/services/new_book/query_service.py` 的行级忽略。以 `pyproject.toml` 为 mypy 配置源。

## 前端交互与加载

涉及交互或加载时，查阅 [Modern Web Guidance](https://github.com/GoogleChrome/modern-web-guidance) 的相关主题，例如 `tabs`、`menu` 或 `optimize-image-priority`。使用其 CLI 时设置 `DISABLE_TELEMETRY=1`。在 PR 中说明采用的条目以及验证过的浏览器行为或测量结果。

## 检查、构建和翻译

- 检查命令以工作流 `.github/workflows/ci.yml` 和其引用的配置为准。改动较小时可先用 `python -m pytest tests/test_<模块>.py -q --no-cov` 跑局部回归。Windows 上可用项目虚拟环境的解释器，按 CI 与 `Makefile` 执行相应命令。
- `make check` 会更新翻译目录。排查消息是否漏录时，先独立运行 `make i18n-drift`，Windows 没有 Make 时可运行 `python scripts/check_i18n_drift.py`。更新翻译目录的步骤见 `Makefile` 的 `translations`。
- `npm run build` 调用 `scripts/build_frontend.mjs` 生成静态包和指纹清单。正式测试入口和根目录调试脚本的约定见 [CONTRIBUTING](../CONTRIBUTING.md)。

## 同步、查询与安全回归

- 新书速递修改同步编排、入库或查询时，查 `tests/test_new_books_routes.py` 和 `tests/` 下对应服务的测试。同步引擎的并发编排使用 `ThreadPoolExecutor`，入库靠 `batch_id` 处理重复批次。
- 获奖书批量元数据及查询数量检查可从 `tests/test_n_plus_one_regression.py` 和 `test_save_book_metadata_batch_uses_single_select` 定位。
- `deep-translator` 的移除原因和缺少该依赖时的回退行为见 `app/services/free_translation_service.py`。管理接口令牌寿命、单次使用语义和残余风险见 [SECURITY](../SECURITY.md) 及 `tests/test_csrf_token_single_use.py`。

## Hugging Face Space 发布

Space 由 CI 的 `deploy` 作业将 `main` 同步到镜像仓库，推送会触发平台重建。曾有现场补丁造成镜像分叉，后续从主仓库复现困难。排查发布时核对 CI 同步提交和 Space 构建版本。重启只会重启已同步的版本。同步时保留 Space 仓库 `README.md` 中的 SDK 配置，运行差异通过 `SPACE_ID` 和 `app/utils/space_runtime.py` 处理。
