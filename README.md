# ScreenText 屏幕取字

看得到、却复制不了的文字，一键抓出来。

机房里老师用教务系统投屏的代码、禁止复制的网页、图片里的文字——按个热键，
屏幕上的字就进了剪贴板，直接粘贴就能用。

**不落盘、不驻留**：截图只在内存里存在几百毫秒，识别完立刻释放，不保存任何图片；
退出即彻底结束，没有后台进程、没有托盘残留、没有开机自启。全程离线，不上传任何内容。

## 快捷键

| 热键 | 作用 |
| --- | --- |
| `F8` | 框选区域取字（拖一个框，只识别框里的内容） |
| `F9` | 当前窗口取字（先直接读控件文字，读不到自动改用 OCR） |
| `F10` | 全屏取字（覆盖所有显示器） |
| `F11` | 切换「代码模式」（英文引擎，代码符号更准） |
| `F12` | 退出（急用即退） |

识别结果会显示在窗口里，**可以继续编辑**，再点「复制全部」或「复制选中」。
默认勾选「识别后自动复制」，去掉勾就只看不复制。

## 两个引擎

* **控件直读（UIA）**：走 Windows 无障碍接口，直接把窗口里的文字取出来。
  不截图、不识别，又快又准，适合普通网页、文档、编辑器。
* **OCR**：投屏画面、视频、图片这类"整个就是一张画面"的内容，控件里没有文字，
  只能用光学字符识别。这里用的是 **Windows 自带的 `Windows.Media.Ocr`，不需要下载任何模型**，
  所以整个工具很轻。

OCR 的结果会按每个词的坐标**重新聚合行、还原缩进和列间距**，粘回编辑器不会挤成一坨；
以英文为主的行还会把全角标点转回半角（`：`→`:`），并把被拆散的运算符拼回去（`! =`→`!=`）。

## 安装与使用

需要 Windows 10/11 和 Python 3.9+。

```bash
git clone <你的仓库地址>
cd ScreenText
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python screentext.py        # 也可以直接双击 启动-ScreenText.bat
python screentext.py --check              # 环境自检
```

命令行模式（用一次就走，不开常驻窗口）：

```bash
python screentext.py region            # 框选一次，复制后退出
python screentext.py full -o           # 全屏取字并打印到终端
python screentext.py window            # 读取当前窗口文字
python screentext.py region --code     # 代码模式
python screentext.py region --no-copy  # 不写剪贴板
```

## 装不了 Python 的机房电脑

用 `ScreenText.ps1`，**零依赖**，只调用 Windows 自带的 OCR 和 .NET：

```powershell
powershell -ExecutionPolicy Bypass -File .\ScreenText.ps1          # 框选取字
powershell -ExecutionPolicy Bypass -File .\ScreenText.ps1 -Full    # 全屏取字
powershell -ExecutionPolicy Bypass -File .\ScreenText.ps1 -Code    # 代码模式
powershell -ExecutionPolicy Bypass -File .\ScreenText.ps1 -NoCopy  # 只打印不复制
```

如果被组策略挡住，右键 `ScreenText.ps1` → 属性 → 勾选「解除锁定」，
或者让老师执行一次 `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`。

## 想打包成 exe

```bash
pip install pyinstaller
pyinstaller -F -w -n ScreenText screentext.py
```

生成的 `dist\ScreenText.exe` 可以拷到 U 盘里，在任何电脑上双击运行。

## 常见问题

**提示没有可用的 OCR 语言包**
打开「设置 → 时间和语言 → 语言和区域 → 中文(简体) → 语言选项」，勾选「光学字符识别」并下载。

**代码里的 `==` 识别不出来**
这是 Windows 自带 OCR 引擎的已知弱点：连续符号（`==`、`!=`、`|`）容易漏认或拆开。
程序已经做了自动合并和缩进还原，但仍建议在结果窗口里扫一眼再粘贴。
识别大段代码时，把字号调大一点、或用 `F11` 代码模式，准确率会明显提高。

**F9 读当前窗口读到的内容很少**
tkinter、游戏、视频播放器、部分 Electron 应用不会把文字暴露给无障碍接口，
这种情况程序会自动退回 OCR，按窗口范围识别。

**热键没反应**
某些全屏程序或远程桌面会独占键盘钩子。可以先点主窗口上的按钮，或用命令行模式。
另外 F10/F11 在部分笔记本上是多媒体键，需要配合 `Fn` 一起按。

**多显示器 / 高分屏缩放**
框选遮罩覆盖整个虚拟桌面（所有显示器）。程序声明了 Per-Monitor DPI 感知，
125%/150% 缩放下框选位置也不会偏移。

## 使用边界

请只用于取回你自己需要的文字（例如课堂上老师写的示例代码）。
网站或课件禁止复制往往是出于版权考虑，本工具不用于绕过任何付费、
登录或技术保护措施；使用者需自行遵守相关网站与材料的使用条款。

## License

MIT
