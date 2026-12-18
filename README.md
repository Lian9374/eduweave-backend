# EduWeave Backend

EduWeave 是以课程为中心的多智能体教学平台。本仓库包含后端源代码、数据库迁移、测试与合成演示素材。

- **课程与权限**。注册、登录、课程成员授权、课程资料及版本、教师审批和版本发布。
- **知识与检索**。私有 MinIO 存储、PDF 分页索引、pgvector 向量与关键词检索、页码引用、Neo4j 概念图投影。
- **智能体与编排**。Teaching、Learning、Management、Evaluation 的契约和工具授权，LangGraph 工作流、Celery Worker、重试与恢复、SSE 和运行记录。
- **教学闭环**。教材建课并发布 V1、学生答疑与练习、学情报告和局部修订并发布 V2。

## 本地启动

需要 Docker 和 Compose。以下命令在仓库根目录执行。

```powershell
docker compose run --rm --build api python -m alembic upgrade head
docker compose up -d --build --wait
```

API 默认监听本机 8000 端口。通过 `http://127.0.0.1:8000/docs` 查看 OpenAPI 文档，使用 `/health/live` 和 `/health/ready` 检查健康状态。另开本地实例时使用不同的 Compose 项目名和端口。

配置默认值用于本地开发，参考 `.env.example`。默认模型是可复现的模拟模型。配置真实模型时，将服务端点、模型标识和密钥放入本地环境。演示数据请使用独立的 Compose 项目及 `.env.demo.example`。自编 PDF 与数据口径见 [演示材料](docs/DEMO_MATERIALS.md)。

## 后端测试

```sh
docker compose -p eduweave-backend-test --env-file .env.demo.example up -d --wait postgres neo4j redis
docker compose -p eduweave-backend-test --env-file .env.demo.example run --rm --build api python -m alembic upgrade head
docker compose -p eduweave-backend-test --env-file .env.demo.example run --rm api python -m alembic check
docker compose -p eduweave-backend-test --env-file .env.demo.example run --rm api python -m ruff check .
docker compose -p eduweave-backend-test --env-file .env.demo.example run --rm api sh -c 'EDUWEAVE_TEST_DATABASE_URL="$DATABASE_URL" EDUWEAVE_TEST_S3=1 EDUWEAVE_TEST_NEO4J=1 python -m pytest -q -rs'
```

请在单独的测试数据库中执行集成测试。固定评测集、运行器和测试位于 `evals/`。
