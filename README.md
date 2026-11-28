# 陶驿窑务·预检记录分片

加权 Rendezvous Hash 重算候选归属，结合每轮搬迁字节预算生成可执行计划。面向演示数据和本地复现，场景、操作剧本和业务边界见 [BUSINESS.md](BUSINESS.md)。

## 业务模块

- 窑口节点
- 预检批次
- 重分片预算
- 搬迁清单
- 试算额度借用

## 试算额度借用

每座窑口库登记一份试算额度（字节）。提交试算时，按盘点批次的现有归属和字节数在对应库占用额度；本库余量先抵，不够才向有空闲额度的库借差额。涉及多库的试算拿齐额度才开跑；出借库一旦有试算排队就停止出借，已开跑的借额保留到试算结束，归还后按队列顺序先补给出借库自己的排队单。执行中断恢复时沿用原借额，旧进程持过期令牌回来无权归还。所有分配在数据库事务内串行完成，并发借用同一库的余量不会超发。

- `GET /quotas` 查看各库额度、占用、借出和排队需求；`POST /quotas`（经办员）登记或调整额度，未登记的库按零额度自动登记。
- `GET /runs/{执行编号}/quota` 查询该执行借自哪座库、借了多少、在等什么（缺口与原因）。
- 执行记录页面会显示所选执行的额度占用、借入记录和等待原因。

## 本地运行

```sh
cp -n .env.example .env
docker compose up -d --build --wait
```

- 工作台 `http://127.0.0.1:18301`
- FastAPI 文档 `http://127.0.0.1:19301/docs`
- MySQL 8.0 端口 `127.0.0.1:17801`，账号 `app`，演示库 `workflow`
- `docker compose exec -T backend python -m scripts.seed_demo` 手动重跑演示数据
- `docker compose logs -f backend worker` 查看运行情况
- `docker compose down` 停容器并保留演示卷

### 演示账号

统一密码 `Demo-Walkthrough-2026`。

| 账号 | 角色 | 能执行的操作 |
|---|---|---|
| `operator` | 经办员 | 读取档案、创建实验输入、提交执行、导出结果 |
| `reviewer` | 复核员 | 读取、导出和签署结果 |
| `viewer` | 观察员 | 读取、导出已有结果 |

`SEED_DEMO=true` 启动时生成账号与一个业务样例。工作台新建档案会预填样例。可编辑表单中的数值、文本和结构化 JSON 后提交。业务说明中的原始文件是上游示例，演示数据通过表单录入。角色枚举位于后端 `src/constants/workflow.py` 与前端 `src/constants/workflow.js`。执行状态枚举也位于这两个文件，使用于队列、列表和执行详情。证据校验码是报告 JSON 按 UTF-8、键排序且省略多余空格序列化后的 SHA-256。

## 工程结构

| 服务 | 实现 |
|---|---|
| frontend | Nginx 与原生 HTML、CSS、JavaScript |
| backend | Python 3.11、FastAPI、SQLAlchemy |
| worker | Python 持久队列执行与 Redis 唤醒信号 |
| db | MySQL 8.0，持久卷保存档案、执行、证据及审计 |
| redis | Redis 7，追加日志卷保存队列唤醒信号 |

编辑 `backend/src/services/domain.py` 可修改试算方法与业务表单说明。API 路由、数据定义和页面位于 `backend/src/routes/`、`backend/src/models/` 与 `frontend/src/pages/`。开发时更新源文件后重新构建对应服务。

后端测试不依赖 MySQL 与 Redis，在 `backend` 目录下用 `python -m unittest discover -s tests` 运行（SQLite 驱动额度分配与端到端流程）。

`.env.example` 提供 `FRONTEND_PORT`、`BACKEND_PORT`、`DB_PORT`、`DB_PASSWORD`、`AUTH_KEY` 、`SEED_DEMO` 与 `NETWORK_SUBNET`。修改 `NETWORK_SUBNET` 可避开本机现有容器网段。所有发布的端口绑定本机回环地址。接入独立部署前需配置自己的凭据并按业务范围做独立验收。

[MIT License](LICENSE)
