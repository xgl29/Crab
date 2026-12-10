# 工业标讯工作台 V3.1.1

本地单机的工业招投标采集与商机管理工作台。需要 Python 3.10 或更高版本。下载 ZIP 后完整解压至可写目录。

- Windows x64 双击「启动工作台_Win_x64.bat」。也可执行 `py -3 tender_workbench.pyz serve --open`。
- Linux x86_64 可执行 `chmod +x tender_workbench_linux_x64` 后运行 `./tender_workbench_linux_x64 serve`，或直接用 `python3 tender_workbench.pyz serve`。
- 浏览器访问 http://127.0.0.1:8765 。默认数据文件位于程序旁的 `data/tenders.sqlite3`。升级前关闭旧程序并备份旧数据库与附件目录，具体步骤见 Word 操作说明。
- 如果端口已占用，执行 `python tender_workbench.pyz serve --port 8766`，浏览器打开相应端口。
- 浏览器渲染与 PDF/XLSX 文字解析使用可选依赖。Windows 可运行随包安装脚本。浏览器安装后在网页执行「验证浏览器启动」。
- 自测命令为 `cd src` 后运行 `python -m unittest discover -s tests -v`。

本次升级请先阅读 `docs/V3.1.1_升级与复测说明.md`。

建议首次启动先加载六条离线样本，搜索 `DEMO-100`，在任一标包详情核对两包截止时间。清理候选支持预览和恢复，并保护标包事件与人工复核。轮动保留前次历史位置，平台实时抽验完成后可在目录中手动启停。台账的导出按当前筛选条件生成 CSV 摘要。

`docs/` 内含 V3.1 操作说明和验证记录。V3.0 原设计文档仅用于查阅旧版。
