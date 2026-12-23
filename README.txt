EdgeNote Windows 桌面悬浮便签 — 打包与使用说明
==============================================

本压缩包已升级支持在软件界面内直接填写云端配置（无需改代码重新打包）。

【方式一：本机一键生成 EXE（最快捷）】
1. 解压本压缩包到任意目录（例如 D:\EdgeNote）。
2. 如电脑尚未安装 Python，请先安装 Python 3.10+（https://www.python.org/downloads/），
   安装界面务必勾选左下角 "Add Python to PATH"。
3. 双击运行 `build_exe.bat`，脚本会自动使用国内清华镜像源安装依赖并生成 `dist\EdgeNote.exe`。
4. 生成后即可把 `EdgeNote.exe` 复制到任意 Windows 电脑双击使用，不再依赖 Python。

【方式二：本机不装 Python，用 GitHub 免费云端编译 EXE】
1. 在 GitHub 新建一个仓库，将本压缩包内所有文件（含 `.github` 文件夹）上传。
2. 点击仓库顶部 `Actions` -> 选择 `Build EdgeNote Windows EXE` -> 点击 `Run workflow`。
3. 等待约 2 分钟编译完成，点击进入任务页面，在底部 Artifacts 处直接下载 `EdgeNote-Windows-EXE` 即得 `EdgeNote.exe`。

【云端同步配置（可选，不配置也能离线正常使用）】
1. 在 https://supabase.com 免费创建项目。
2. 打开项目左侧 SQL Editor，粘贴并运行 `supabase_init.sql` 中的建表语句。
3. 在项目 Settings -> API 复制 Project URL 和 anon public Key。
4. 打开 EdgeNote.exe，点击右上角「登录」，将 URL 和 Key 填入上方配置框，注册/登录账号即可跨电脑自动同步。
