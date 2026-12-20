# LineBoot

极简线条风跨平台（Windows 10/11 x86_64 + Linux x86_64 / ARM64 / LoongArch64）全场景装机工具。

支持用普通大容量 U 盘按镜像大小自动切分 **GPT Ventoy 主区 + 末尾多独立分区**，单次混刷常规系统 / 兆芯 x86 麒麟 + 龙芯 3A5000+（LoongArch64）与华为麒麟（ARM64）镜像，支持 **多盘并发混刷**、**母盘自适应克隆**、**写盘前自动数据识别及校验备份** 以及 **目标机引导报错自动写盘日志与「故障诊断」页**。

## 目录结构

- `src/lineboot/core/`：纯 Python 跨平台核心（ISO9660/El Torito 解析、GPT 规划、FAT/GRUB 修补、数据扫描与校验备份、Ventoy 包管理与 LoongArch64 原生 Ventoy GPT 构建器、混刷/克隆引擎）
- `src/lineboot/core/platform/`：`DiskBackend` 抽象与 Windows / Linux / Mock 实现
- `src/lineboot/ui/`：`PySide6 -> PyQt6 -> PyQt5` 兼容层与极简线条风 Qt 界面
- `packaging/windows/`：PyInstaller 绿色便携版打包（含 UAC 提权清单）
- `packaging/linux/`：纯 Python 生成 `Architecture: all` 通用 `.deb`（内嵌 `pycdlib`，适配 x86_64 / ARM64 / LoongArch64）
- `tests/`：全链路零物理盘接触自动化测试

## 开发与验证

```powershell
# 使用 uv 创建 Python 3.12 环境并安装依赖
uv venv --python 3.12
uv pip install -e ".[gui,dev]"

# 运行全套自动化测试（无头 Qt + MockDiskBackend）
$env:QT_QPA_PLATFORM='offscreen'; .venv\Scripts\pytest.exe -v

# 以虚拟 U 盘演练模式启动 GUI（不接触真实磁盘）
.venv\Scripts\python.exe -m lineboot --mock

# 构建 Linux 跨架构通用 .deb 包
.venv\Scripts\python.exe packaging\linux\build_deb.py

# 构建 Windows PyInstaller 绿色便携版
powershell -ExecutionPolicy Bypass -File packaging\windows\build_win.ps1
```

## 离线 Ventoy 核心包

将官方 Ventoy 发行包（`.zip` / `.tar.gz`）解压至程序同级 `vendor/ventoy/`，或在软件右上角「设置」中直接导入本地压缩包。
