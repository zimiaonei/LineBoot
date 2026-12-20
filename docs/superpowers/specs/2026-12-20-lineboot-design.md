# LineBoot 产品与架构设计文档

> **项目定位**：极简线条风跨平台（Windows 10/11 x86_64 + Linux x86_64 / ARM64 / LoongArch64）图形化全场景装机工具
> **状态**：已由用户批准（2026-12-20）

## 1. 目标与边界
- **定位**：极简线条风、跨平台（**Windows 10/11 x86_64** + **Linux x86_64 / ARM64 / LoongArch64**）图形化全场景装机工具。
- **核心场景**：任意普通大容量 U 盘 → 纯 **GPT** 自动切分 **「Ventoy 主区 + 末尾多独立分区」** → 单次混刷常规系统 / 兆芯 x86 麒麟 + 龙芯 3A5000+（`loongarch64`）与华为麒麟（`aarch64`）镜像；同时提供 **多盘并发混刷**、**母盘自适应克隆** 与 **擦盘前智能数据识别/自动备份**。
- **非目标**：不做老龙芯 3A3000/3A4000 的 MBR + PMON；不做 ISO 下载器 / PXE / Ventoy 主题持久化编辑；首版不做 macOS。
- **安全红线（反目标）**：
  - 严禁误擦系统盘、本地固定硬盘、克隆母盘或备份目标盘；
  - 严禁静默抹除有数据的 U 盘（含主机不可直接读取的 `ext4`/加密分区）；
  - 严禁遇到 >4GB `filesystem.squashfs` 报错推给用户手动折腾；
  - 主界面不堆砌底层扇区/GUID/命令行术语，细节收纳进底部可折叠日志抽屉。

## 2. 技术路线与多平台适配（方案 B + Linux 全架构）
- **统一栈**：`Python >= 3.8` + `QtWidgets`（`QSS` 极简线条主题 + `QPainter` 自绘矢量图标与分区标尺）+ 纯 Python `pycdlib`（ISO9660/RockRidge/Joliet/El Torito 解析）+ 抽象磁盘后端 `DiskBackend`。
- **Qt 多架构双轨兼容层（`ui/qt_compat.py`）**：
  - 按 `PySide6 -> PyQt6 -> PyQt5` 自动加载，仅使用 Qt5/Qt6 公共稳定 API。
  - **Windows**：PyInstaller 打包内嵌 `PySide6` + UAC 管理员清单，绿色便携运行。
  - **Linux（银河麒麟 V10 / 统信 UOS / Ubuntu / Debian）**：直接复用系统源自带的 `python3-pyqt5`（解决龙芯 `loongarch64` 无 PySide6 官方轮子问题），同时支持已装 `PySide6` 的新版发行版。
- **Linux 多架构 Ventoy 写入策略**：
  - `x86_64` / `aarch64` / `mips64el` 宿主机：调用官方 `Ventoy2Disk.sh -I -g -r <MB>`（完成后将主区格式化为 4 KiB 簇 `NTFS`，缺 `mkfs.ntfs` 时回退 `exFAT`/`FAT32`）。
  - **`loongarch64`（龙芯 3A5000+）宿主机**：因官方 `Ventoy2Disk.sh` 暂无 `loongarch64` 辅助二进制，自动切换至 **纯 Python + 系统工具（`sgdisk`/`parted` + `mkfs.ntfs`/`exfat` + Python `lzma`）原生 Ventoy GPT 构建器（`ventoy_native.py`）**，直接解析官方 Ventoy 压缩包里的 `boot.img`、`core.img.xz`、`ventoy.disk.img.xz` 写入完全一致的 GPT 布局。
- **Ventoy 核心包离线优先**：① 程序同级 `vendor/ventoy/` 内置目录；② 设置中指定本地离线 Ventoy `.zip` / `.tar.gz` / 解压目录；③（联网可选）一键拉取官方 Release 并做 SHA-256 校验缓存。
- **多平台打包交付**：
  - **Windows**：`packaging/windows/` 一键生成绿色便携目录（内含 UAC 清单与 Ventoy 放置规范）。
  - **Linux**：`packaging/linux/build_deb.py` 生成 **`Architecture: all` 跨架构通用 `.deb` 包**（内嵌纯 Python `pycdlib`，不依赖外网 pip；`Depends: python3 (>= 3.8), python3-pyqt5 | python3-pyside6, parted, dosfstools, ntfs-3g, policykit-1`），同一份 `.deb` 直接安装运行在 **x86_64、华为麒麟/鲲鹏 ARM64、龙芯 3A5000+ LoongArch64** 桌面系统上，配齐 `.desktop` 与 `pkexec` 提权策略。

## 3. GPT 分区布局与国产/龙芯引导设计

```text
LBA 0..2047       | Protective MBR + Primary GPT + Ventoy core.img (1 MiB)
Partition 1       | [Ventoy 主区]     NTFS   | 占满剩余空间（存常规系统与兆芯 x86 ISO；支持无损缩容扩容）
Partition 2       | [VTOYEFI]        FAT16  | 32 MiB ESP（Ventoy UEFI 引导）
Partition 3..N    | [末尾独立分区群]  自动切分 | 位于 Ventoy 保留空间内，依次放龙芯/华为麒麟镜像
Tail 33 Sectors   | Backup GPT Header & Table
```

1. **ISO 自动探测与路由（`core/iso_inspector.py`）**：
   - 秒级读取 ISO 目录树及 El Torito 嵌入式 `efiboot.img`，识别架构：
     - `BOOTLOONGARCH64.EFI` / `BOOTLOONGARCH.EFI` -> **LoongArch64（龙芯）** -> 默认归入「末尾独立分区」；
     - `BOOTAA64.EFI` -> **ARM64（华为麒麟/鲲鹏/飞腾）** -> 默认归入「末尾独立分区」；
     - `BOOTX64.EFI` / Windows `install.wim|esd` -> **x86_64（常规/兆芯）** -> 默认归入「Ventoy 主区」（Windows 镜像锁定在 Ventoy 主区；Linux/国产 GRUB 镜像可一键切换归属）。
2. **末尾独立分区自动双策略（严格保留原厂签名 `BOOT*.EFI`，不替换未签名二进制）**：
   - **策略 1 · 单 FAT32 释放**（内部最大单文件 `< 4 GiB - 1` 且镜像 `<= 30 GiB`）：
     - 按 `align_1MiB(iso_size + max(128MiB, 5%))` 建区，写文件期间挂载为 Basic Data FAT32，完整解压并自动补齐缺失的 `/EFI/BOOT/BOOT*.EFI`、修补超 11 字符 `grub.cfg` 卷标引用；
     - 卸载后将 GPT 类型切换为 **ESP (`C12A7328-F81F-11D2-BA4B-00A0C93EC93B`)**——国产 UEFI 100% 识别且插回 Windows 不弹多余盘符。
   - **策略 2 · 引导小分区 + 原盘 ISO9660 直写双区**（内部含 `>= 4 GiB` 文件如新版银河麒麟 `filesystem.squashfs`，或用户手选「原盘无损」）：
     - 子分区 A（**64 MiB FAT32 ESP**）：提取原盘 `/EFI/` 原厂引导二进制，并在各标准 GRUB 配置路径写入链式 `grub.cfg`（`search --no-floppy --set=root --label "<原始ISO卷标>"` -> `configfile` 跳转原盘）；
     - 子分区 B（**`align_1MiB(iso_size)`，GPT 类型 Linux Filesystem `0FC63DAF-8483-4772-8E79-3D69D8477DE4`**）：4 MiB 对齐块 RAW 直写原始 `.iso`，彻底无视 FAT32 4GB 限制且 Windows 不弹「需要格式化」提示。
3. **多分区引导防冲突设计**：
   - **ARM64 防抢引导**：末尾含华为麒麟 ARM64 分区时，默认将 `VTOYEFI/EFI/BOOT/BOOTAA64.EFI` 改名为 `.disabled`（设置可开关），防止华为机器先落进 Ventoy。
   - **同架构多镜像无缝切换**：若末尾放入 2 个及以上同架构镜像（例如两版龙芯麒麟或两版华为麒麟），保持各自独立分区结构的同时，自动向首个同架构分区的 `grub.cfg` 注入跳转菜单项（`[LineBoot] 切换到: <镜像名>` -> `chainloader`）。

## 4. 核心工作流与写盘前数据保护
### 4.1 写盘前数据识别与备份闭环（混刷与克隆均强制触发）
1. **全盘扫描**：可读用户数据（忽略空盘、`System Volume Information`、`$RECYCLE.BIN`、`LOST.DIR` 等系统目录）、不可直接读取的非空分区（如 Windows 下的 `ext4`、BitLocker/LUKS 等加密或异构分区）、纯空盘。
2. **备份决策弹窗**：
   - 选项 A：自动找空盘备份并继续（默认推荐，筛选本地固定磁盘，`free >= total * 1.1 + 1 GiB`，优先非系统盘最大空闲盘，次选系统盘，建 `LineBoot_Backup_YYYYMMDD_HHMMSS/<盘名_序号>/`）；
   - 选项 B：自选父目录并自定义新建子文件夹名（默认时间戳），校验非目标盘且空间充足；
   - 选项 C：跳过备份直接清空（必须手动勾选二次确认框；不可直接读取分区额外高亮警示）。
3. **备份强校验**：流式复制并核对「文件数 + 总字节数」完全一致后才允许进入擦盘阶段。

### 4.2 模式一：混刷制盘（单盘 / 多盘并发）
拖入镜像自动分类与估算容量 -> 实时线条标尺展示 GPT 切分比例 -> 勾选 1~N 块任意容量 U 盘 -> 备份预检 -> 默认 4 路并发（可调 1~8）各自独立执行与进度展示，单盘失败互不拖累。

### 4.3 模式二：母盘克隆（自适应多盘复刻）
选定 1 块已测通 GPT+Ventoy 母盘 -> 自动透视 Ventoy 已用文件体积 + 末尾独立分区清单 -> 算出最低容量门槛（`Ventoy已用 * 1.05 + 32MiB + 末尾总大小 + 256MiB`）-> 备份预检 -> 安装对应保留空间 Ventoy GPT -> 单次读母盘 4 MiB 块并发扇出 RAW 写入多张目标盘末尾分区 -> 同步拷贝母盘 Ventoy 主区文件（跳过旧 `LINEBOOT_LOGS/boot_error_*.log`）并校验。

### 4.4 模式三：引导报错自动记录与「故障诊断」
- **第 1 层（GRUB2 阶段）**：末尾 FAT32 / 64MB 引导小分区预分配 1024 字节 `EFI/BOOT/lineboot.env`，通过 `save_env` 自动记录 `grub_entered`、`searching_iso`、`err_iso_not_found`、`loading_kernel`、`err_kernel_failed`、`err_initrd_failed`、`kernel_handed_off` 等状态与 `$grub_cpu`/`$grub_platform`，并保留 `.orig` 与 `[LineBoot] 纯净原版引导` 兜底菜单项。
- **第 2 层（Initramfs/内核阶段）**：在策略 1（FAT32 释放）中附加纯 Python `newc` CPIO+gzip 叠加包 `/EFI/BOOT/lb-diag.cpio.gz`（含 `initramfs-tools` `scripts/panic/99lineboot_log` 与 `dracut` emergency hook），进不去系统触发 panic/emergency 时自动挂载 U 盘 `Ventoy` 主区或末尾 ESP 写入 `LINEBOOT_LOGS/boot_error_*.log`（含 `uname -a`、`/proc/cmdline`、`/proc/partitions`、`blkid`、`dmesg` 末尾 200 行、`casper.log` / `rdsosreport.txt`）。
- **第 3 层（LineBoot「故障诊断」页）**：插回电脑后自动读取 Ventoy 主区与末尾隐藏 ESP 分区中的 `lineboot.env` 与 `.log`，智能识别常见故障特征（含 `never_booted` 的 Stage 0 Secure Boot / 接口 / 架构提示）并支持一键导出 `.txt` 报告和清空旧日志。

### 4.5 模式四：「U盘管理」无损 NTFS 缩容切分与增量维护
- **默认 NTFS 主区**：Windows 下 `Ventoy2Disk.exe` 传入 `/FS:NTFS`（并校验必要时重格为 4 KiB 簇 NTFS）；Linux 下原生构建与 `Ventoy2Disk.sh` 完成后统一使用 `mkfs.ntfs -Q -c 4096 -L Ventoy`。
- **增量追加新镜像（不格式化）**：
  - 常规 x86 镜像直接校验拷贝至 Ventoy 主区；
  - 末尾独立分区镜像优先**最佳适应复用盘尾已有空位**；无足够空位时（NTFS 且 `VTOYEFI` 紧邻主区），自动读取并校验完整 32 MiB `VTOYEFI` → 无损压缩 `NTFS` 主区（Windows 走 `Get-PartitionSupportedSize` + `Resize-Partition`，Linux 走 `ntfsresize --info / --no-action / --size`）→ 将 `VTOYEFI` 紧贴新主区末尾左移写入（非重叠时先写数据并刷盘再改 GPT 表项，并清零旧偏移前 64 KiB）→ 在腾出的连续空位内按 1 MiB 对齐创建并写入新独立分区（支持 FAT32 释放、>4 GiB 双区原盘与 RAW `.img`）。
- **单项删除与空间回收**：支持单独删除主区文件或末尾独立分区项（双区 `BOOT + ISO` 自动成对删除），变更后自动重算同架构首个 ESP 的 `grub.cfg` 链式跳转菜单及 `VTOYEFI/BOOTAA64.EFI` 防抢引导状态；当 `VTOYEFI` 后出现相邻空位时支持一键右移 `VTOYEFI` 并无损扩容 `NTFS` 主区回收空间。
- **旧版 `exFAT` 兼容保护**：检测到老版 `exFAT` 主区时明确提示不支持无损缩容，仍允许主区增删 ISO、删除末尾分区与复用已有盘尾空位。

## 5. 极简线条风视觉规范
- 画布 `#FAFAFA`，卡片 `#FFFFFF`，结构线 `1px solid #D4D4D8`，强调/选中边框 `1.5px solid #111111`，微圆角 `4px`，无阴影无渐变。
- 强调色：Ventoy 靛蓝 `#1D4ED8`，独立分区深墨 `#18181B`（双区原盘用 45° 斜线建筑填充），成功 `#15803D`，警示 `#B45309`，错误 `#B91C1C`。
- `QPainter` 绘制 1.5px 圆角端点几何矢量图标，等宽数字显示容量/速度/进度。

## 6. 敲定的 6 项工程默认决策
1. 保留原厂签名引导文件，不捆绑未签名第三方 GRUB。
2. Windows 镜像锁定在 Ventoy 主区。
3. 向下兼容 Python 3.8 + 离线 `.deb` 内嵌纯 Python `pycdlib`；Linux 缺 `sgdisk` 时自动回退至 `parted`。
4. 不可读分区防误删，强制警告并二次确认。
5. 同架构多镜像自动在首个同架构分区的 `grub.cfg` 注入链式跳转菜单项。
6. 支持单分区 `.img`（按文件头设 ESP 或 Linux FS GUID）；嵌套多分区整盘 `.img` 明确提示改用 `.iso`。
