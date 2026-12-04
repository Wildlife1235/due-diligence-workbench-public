# 一键尽调工作台

本仓库包含 3218 工作台前端、Node.js 本地代理、Python 尽调后端、报告模板、测试和 Dify 工作流示例。项目支持材料上传、识别、审稿和报告生成；模型和外部服务需自行配置。

## 目录

- `frontend/`：工作台静态页面和代理服务。
- `backend/app/`：Python 后端、报告模板和测试。
- `backend/run_local_dify.py`：后端本地启动程序。
- `workflows/`：Dify 工作流 DSL。

## 本地运行

需要 Node.js、Python 3.12 及后端依赖。以下命令从仓库根目录运行。先创建虚拟环境并安装后端依赖：

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r backend/app/requirements.txt
cp backend/local-bailian.env.example backend/local-bailian.env
```

编辑 `backend/local-bailian.env`，填写获准使用的模型 API 地址和密钥；该文件已被 Git 忽略，请勿提交。配置本地可用的数据目录和报告访问地址，然后启动后端：

```bash
.venv/bin/python backend/run_local_dify.py
```

另开一个终端，在仓库根目录启动前端：

```bash
node frontend/server.mjs
```

浏览器打开 [http://localhost:3218/workbench](http://localhost:3218/workbench)。前端默认代理到 `127.0.0.1:8792`；也可通过 `PORT`、`BACKEND_HOST`、`BACKEND_PORT` 配置。完整识别流程取决于所配置的模型、OCR 和 Dify 服务。

## 测试

```bash
cd backend/app
../../.venv/bin/python -m pip install pytest
../../.venv/bin/python -m pytest -q
```

配置示例包含环境特定的地址，其他环境需按实际情况调整。不要提交密钥、客户材料、运行数据或日志。
