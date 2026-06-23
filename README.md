# ExpoAgentBrowserGuard

浏览器主控页面守护程序。程序读取当前目录下的 `program.json`，找到第一个 `type` 为 `webpage` 且带 `url` 的节目作为主控页面。

## 运行

首次安装依赖：

```powershell
uv sync
```

```powershell
uv run python main.py
```

后续直接运行：

```powershell
uv run python main.py
```

Chrome 需要带远程调试端口启动，例如：

```powershell
chrome.exe --remote-debugging-port=9222 --remote-allow-origins=*
```

## 编译

```powershell
uv run pyinstaller --onefile --windowed --icon favicon.ico --name ExpoAgentBrowserGuard main.py
```

编译后的程序读取 `ExpoAgentBrowserGuard.exe` 同级目录下的 `program.json`。

## 日志

程序会自动在可执行文件同级目录创建 `logs` 目录，并写入：

```text
logs/ExpoAgentBrowserGuard_20260622.log
```

日志按 2 MB 滚动，最多保留 5 个历史文件。

## 行为

- 找不到 `program.json`，或其中没有 `type: "webpage"`，每 10 秒重新读取一次。
- 找到主控 URL 后，每 1 秒通过 Chrome DevTools 标准接口 `http://127.0.0.1:9222/json` 检查页面状态。
- 主控页面不存在或不是当前激活标签页时，在屏幕右下角显示“返回展厅”悬浮按钮。
- 点击按钮后：
  - 主控页面存在：激活主控页面，并关闭 `parentId` 不是主控页面 id 的其他页面。
  - 主控页面不存在：新建页面打开主控 URL，等待加载完成，并关闭其他与主控页面无关的页面。
- 主控页面已激活时，隐藏悬浮按钮。
