# BookRank3 项目指引

## L1 全局底线

- 以用户当前指令、当前代码库及生效的规则为准。需要作出假设时先说清，复杂改动先简述方案。
- 只改任务相关文件，保留已有改动。优先复用现有实现。需要注释时解释原因。提交只纳入本次已审改动。
- 在输入边界复用现有校验和权限检查，使用最小权限。禁止硬编码、记录或提交密钥。新增生产依赖先问用户。

## L2 项目地图

| 任务 | 入口 |
| --- | --- |
| 启动和配置 | `run.py`、`app/__init__.py` 的 `create_app`、`app/config.py`、`.env.example`、[README](README.md) |
| 页面与静态资源 | Jinja2 模板 `templates/` 和 `templates/mobile/`，原生 JS/CSS 在 `static/js/`、`static/css/` 和 `static/mobile/` |
| Flask 路由与接口 | `app/routes/`、`app/routes/api/`。参数校验在 `app/schemas/`，服务注册、鉴权和 API 帮助函数在 `app/utils/` |
| 业务与数据 | `app/services/`、`app/models/`。新书同步从 `app/services/new_book/sync_engine.py` 进入，入库与查询分别在 `ingestor.py` 和 `query_service.py` |
| 数据库迁移与定时任务 | `migrations/`、`app/tasks/`、`.github/workflows/` |
| 验证 | [CI](.github/workflows/ci.yml) 定义质量门禁，命令与配置见 `Makefile`、`pyproject.toml`、`pytest.ini`、`package.json`。优先用项目虚拟环境，先跑受影响的检查，再按 CI 验证 |
| 术语与协作 | [领域词汇](CONTEXT.md)、[领域文档](docs/agents/domain.md)、[GitHub Issues](docs/agents/issue-tracker.md)、[标签](docs/agents/triage-labels.md) |

## L3 常驻红线

- **接口与服务**。保持现有路由、服务、模型的职责边界。管理接口沿用 `admin_required`，写接口沿用 CSRF 防护并保留令牌单次使用语义。涉及同步、导出或后台任务时保留现有锁、限流和重试语义。新书入库保留 `batch_id` 幂等。
- **数据与依赖**。沿用 SQLAlchemy 的 `db.Column` 模型写法。批量查询保留批量处理，获奖书改动留意 N+1 回归。类型检查误报仅在必要行添加具体错误码，禁止扩大忽略范围。翻译沿用已有回退链，禁止重新引入 `deep-translator`。
- **页面与翻译**。改页面入口、筛选、徽标或交互时检查桌面与移动端。编辑源模板和静态源文件，通过项目构建脚本生成 `static/dist/`，禁止手改产物。改动 `_()` 消息后按 `Makefile` 更新翻译目录，并单独运行漂移检查。
- **测试与发布**。正式回归用例放在 `tests/` 的现有同模块测试中。Hugging Face Space 从 `main` 经 CI 同步，禁止直接改镜像仓库。仅 Space 需要的运行差异集中到 `app/utils/space_runtime.py`，发布前先测试。

## L4 按需归档

- 遇到类型检查、前端交互与加载、翻译门禁、同步回归或 Space 发布问题时，读取 [工程归档](docs/ARCHIVE.md) 对应小节。
- 历史发布见 [CHANGELOG](CHANGELOG.md)，安全决策见 [SECURITY](SECURITY.md)，方案和操作步骤见 `docs/plans/` 与 `docs/runbooks/`。按任务读取相关文档。
