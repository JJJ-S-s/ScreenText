<#
  ScreenText.ps1 —— 零依赖版（只用 Windows 自带的 OCR 和 .NET，适合装不了 Python 的机房电脑）

  用法（在项目目录里打开 PowerShell）：
    powershell -ExecutionPolicy Bypass -File .\ScreenText.ps1          框选区域取字
    powershell -ExecutionPolicy Bypass -File .\ScreenText.ps1 -Full    全屏取字
    powershell -ExecutionPolicy Bypass -File .\ScreenText.ps1 -Code    代码模式（英文引擎，符号更准）
    powershell -ExecutionPolicy Bypass -File .\ScreenText.ps1 -NoCopy  只打印，不写剪贴板

  识别过程只在内存里进行，不保存任何图片；按 Ctrl+C 立即退出。
#>
param([switch]$Full, [switch]$Code, [switch]$NoCopy)
$ErrorActionPreference = 'Stop'

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Runtime.WindowsRuntime
Add-Type -Namespace Win32 -Name Dpi -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();'
$null = [Win32.Dpi]::SetProcessDPIAware()

# 激活 WinRT 类型（PowerShell 5.1 需要这种写法）
$null = [Windows.Media.Ocr.OcrEngine,Windows.Media.Ocr,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.DataWriter,Windows.Storage.Streams,ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() |
  Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
                 $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
  $t = $asTaskGeneric.MakeGenericMethod($type).Invoke($null, @($op))
  $null = $t.Wait(-1)
  $t.Result
}
$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() |
  Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and -not $_.IsGenericMethod })[0]
function AwaitAction($op) {
  $t = $asTaskAction.Invoke($null, @($op))
  $null = $t.Wait(-1)
}

# ---------------- 识别引擎 ----------------
$engine = $null
$tags = if ($Code) { @('en-US', 'zh-Hans-CN') } else { @('zh-Hans-CN', 'zh-Hans', 'en-US') }
foreach ($tag in $tags) {
  $lang = New-Object Windows.Globalization.Language($tag)
  if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    if ($engine) { Write-Host "[ScreenText] OCR 引擎：$tag"; break }
  }
}
if (-not $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
if (-not $engine) {
  throw '系统没有可用的 OCR 语言包。请在「设置 → 时间和语言 → 语言和区域 → 中文(简体) → 语言选项」里勾选「光学字符识别」后重试。'
}

function Is-Cjk([char]$c) {
  $o = [int]$c
  ($o -ge 0x4E00 -and $o -le 0x9FFF) -or ($o -ge 0x3000 -and $o -le 0x303F) -or ($o -ge 0xFF00 -and $o -le 0xFFEF)
}

$fullMap = @{
  '：'=':'; '；'=';'; '，'=','; '（'='('; '）'=')'; '［'='['; '］'=']'; '｛'='{'; '｝'='}';
  '＜'='<'; '＞'='>'; '＝'='='; '＋'='+'; '－'='-'; '＊'='*'; '／'='/'; '＼'='\'; '｜'='|';
  '！'='!'; '？'='?'; '＂'='"'; '＇'="'"; '＃'='#'; '＄'='$'; '％'='%'; '＆'='&'; '＾'='^';
  '＠'='@'; '＿'='_'; '～'='~'; '．'='.'; '｀'='`'
}

function Normalize-Punct([string]$line) {
  # 只在"这一行基本是英文/代码"时把全角标点转回半角，避免破坏中文标点
  $visible = ($line.ToCharArray() | Where-Object { -not [char]::IsWhiteSpace($_) })
  if ($visible.Count -eq 0) { return $line }
  $cjk = @($visible | Where-Object { Is-Cjk $_ }).Count
  if ($cjk / $visible.Count -gt 0.4) { return $line }
  $sb = New-Object System.Text.StringBuilder
  foreach ($c in $line.ToCharArray()) {
    if ($fullMap.ContainsKey([string]$c)) { $null = $sb.Append($fullMap[[string]$c]) } else { $null = $sb.Append($c) }
  }
  return $sb.ToString()
}

function Ocr-Png([byte[]]$png) {
  $ras = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
  # 用 .NET 流包装 WinRT 流，同步写入，省掉一堆异步类型转换
  $net = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForWrite($ras.GetOutputStreamAt(0))
  $net.Write($png, 0, $png.Length)
  $net.Flush()
  $net.Dispose()
  $dec = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($ras)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $bmp = Await ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
  $out = @()
  foreach ($line in $res.Lines) {
    $words = @($line.Words | ForEach-Object { $_.Text })
    $s = ''
    foreach ($w in $words) {
      if ($s -eq '') { $s = $w }
      elseif ((Is-Cjk $s[$s.Length - 1]) -and (Is-Cjk $w[0])) { $s += $w }
      else { $s += ' ' + $w }
    }
    $out += (Normalize-Punct $s)
  }
  $bmp.Dispose(); $ras.Dispose()
  return ($out -join "`n")
}

function Grab([System.Drawing.Rectangle]$r) {
  $bmp = New-Object System.Drawing.Bitmap($r.Width, $r.Height)
  $g = [System.Drawing.Graphics]::FromImage($bmp)
  $g.CopyFromScreen($r.X, $r.Y, 0, 0, $bmp.Size)
  $ms = New-Object System.IO.MemoryStream
  $bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
  $g.Dispose(); $bmp.Dispose()
  $bytes = $ms.ToArray(); $ms.Dispose()
  return $bytes
}

# ---------------- 框选区域 ----------------
$script:sel = $null
$script:drag = $false
$script:startX = 0
$script:startY = 0

function Select-Region {
  $vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
  $f = New-Object System.Windows.Forms.Form
  $f.FormBorderStyle = 'None'
  $f.StartPosition = 'Manual'
  $f.Bounds = $vs
  $f.TopMost = $true
  $f.Opacity = 0.30
  $f.BackColor = 'Black'
  $f.Cursor = 'Cross'
  $f.Add_Paint({
    $e.Graphics.Clear([System.Drawing.Color]::Black)
    if ($script:sel) {
      $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::DeepSkyBlue, 2)
      $e.Graphics.DrawRectangle($pen, $script:sel)
    }
    $font = New-Object System.Drawing.Font('Microsoft YaHei UI', 14, [System.Drawing.FontStyle]::Bold)
    $e.Graphics.DrawString('拖动鼠标框选要复制的文字区域     Esc / 右键 取消', $font, [System.Drawing.Brushes]::White, 24, 24)
  })
  $f.Add_MouseDown({
    param($s, $e)
    if ($e.Button -eq 'Right') { $s.DialogResult = 'Cancel'; return }
    $script:drag = $true
    $script:startX = $e.X
    $script:startY = $e.Y
    $script:sel = New-Object System.Drawing.Rectangle($e.X, $e.Y, 0, 0)
  })
  $f.Add_MouseMove({
    param($s, $e)
    if (-not $script:drag) { return }
    $x = [Math]::Min($script:startX, $e.X)
    $y = [Math]::Min($script:startY, $e.Y)
    $w = [Math]::Abs($e.X - $script:startX)
    $h = [Math]::Abs($e.Y - $script:startY)
    $script:sel = New-Object System.Drawing.Rectangle($x, $y, $w, $h)
    $s.Invalidate()
  })
  $f.Add_MouseUp({
    param($s, $e)
    $script:drag = $false
    if ($script:sel -and $script:sel.Width -gt 6 -and $script:sel.Height -gt 6) { $s.DialogResult = 'OK' }
    else { $s.DialogResult = 'Cancel' }
  })
  $f.Add_KeyDown({ param($s, $e) if ($e.KeyCode -eq 'Escape') { $s.DialogResult = 'Cancel' } })
  $r = $f.ShowDialog()
  $out = $null
  if ($r -eq 'OK') {
    $s = $script:sel
    $out = New-Object System.Drawing.Rectangle($s.X + $vs.X, $s.Y + $vs.Y, $s.Width, $s.Height)
  }
  $f.Dispose()
  return $out
}

# ---------------- 主流程 ----------------
if ($Full) {
  $rect = [System.Windows.Forms.SystemInformation]::VirtualScreen
  Write-Host "[ScreenText] 正在识别全屏 ($($rect.Width)x$($rect.Height))…"
} else {
  Write-Host "[ScreenText] 请拖动鼠标框选要复制的文字区域…"
  $rect = Select-Region
  if (-not $rect) { Write-Host '已取消'; exit 1 }
}

$text = (Ocr-Png (Grab $rect)).Trim()
if (-not $text) { Write-Host '没有识别到文字'; exit 1 }
if (-not $NoCopy) {
  Set-Clipboard -Value $text
  Write-Host "[ScreenText] 已复制 $($text.Length) 字到剪贴板"
}
Write-Output $text
