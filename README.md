# LumaTerra

轻量级本地桌面 AI Agent（LumaTerra Desktop），支持流式对话与思考过程展示、文件读写与精确修改、PowerShell 命令执行、Firecrawl 联网搜索、待办事项（to-do-items）与目标自动续跑（goal）模式、会话历史管理与权限审批。

## GUI 快速开始

1. 安装依赖（Python 3.10+）：

   ```bash
   pip install httpx pywebview pillow
   ```

2. 配置（可选）：复制 `gui/.env.example` 为 `gui/.env` 填入接口信息；不配置时默认读取环境变量 `DEEPSEEK_API_KEY`，联网搜索读取 `FIRECRAWL_API_KEY`（也可在界面「设置」中配置）。

3. 启动：双击 `gui/start.bat`（无 cmd 窗口），需要调试日志时使用 `gui/start_debug.bat`。

## License

MIT License
