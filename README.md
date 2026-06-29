# OneClick Backup — 一键备份工具

Windows 桌面备份工具：多任务、多源路径、定时自动备份、增量复制（robocopy）。

## 功能

| 功能 | 说明 |
|------|------|
| 多任务 | 每个任务独立配置源目录与目标目录 |
| 手动备份 | 一键立即执行 |
| 定时备份 | 按间隔或每日固定时间 |
| 拖拽添加 | 支持拖入文件/文件夹（需 `tkinterdnd2`） |
| 打包 exe | PyInstaller 一键构建 |

## 快速开始

```bash
git clone https://github.com/KingSJPSSS/oneclick-backup.git
cd oneclick-backup
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy config.json.example config.json
python app_jobs.py
```

首次运行后，在 GUI 中配置你的备份源与目标路径。`config.json` 保存在程序目录，**不会**随仓库提交。

## 打包 exe

```bat
build_exe.cmd
```

输出：`dist\OneClickBackup.exe`

## 配置说明

- `config.json` — 运行时任务配置（从 `config.json.example` 复制后修改）
- 旧版单任务格式仍兼容，程序会自动迁移

## 目录结构

```
OneClickBackup/
├── app_jobs.py        # 主程序（多任务 GUI）
├── app.py             # 旧版单任务（保留兼容）
├── backup_engine.py   # robocopy 备份引擎
├── config.py          # 配置读写
├── build_exe.ps1      # 打包脚本
└── config.json.example
```

## 许可证

MIT — 见 [LICENSE](LICENSE)
