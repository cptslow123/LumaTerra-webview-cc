# LumaTerra

轻量级本地桌面 AI Agent（Claude Desktop 风格界面），支持流式对话、思考过程展示、文件读写与编辑、PowerShell 执行、Firecrawl 联网搜索、会话历史与权限审批。

仓库包含 `cli/`（命令行版）和 `gui/`（Python 桌面 GUI 版）。

## GUI 快速开始

1. 安装依赖（Python 3.10+）：

   ```bash
   pip install httpx pywebview pillow
   ```

2. 配置（可选）：

   复制 `gui/.env.example` 为 `gui/.env`，填入 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`。
   不配置时默认读取环境变量 `DEEPSEEK_API_KEY`；联网搜索读取 `FIRECRAWL_API_KEY`（也可在界面“设置”里填写）。

3. 启动：

   - Windows 双击 `gui/start.bat`（无控制台窗口启动），或运行 `python -m gui_app`。
   - 需要查看实时日志时用 `gui/start_debug.bat`。

## License

MIT License，详见 `LICENSE`。
