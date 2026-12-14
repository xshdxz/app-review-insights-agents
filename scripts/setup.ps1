# 本机一键初始化：venv + 依赖 + .env 模板
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

if (-not (Test-Path ".venv")) {
    $created = $false
    foreach ($ver in @("-3.13", "-3.12", "-3.11")) {
        if (Get-Command py -ErrorAction SilentlyContinue) {
            & py $ver -m venv .venv
            if ($LASTEXITCODE -eq 0) {
                $created = $true
                break
            }
        }
    }
    if (-not $created) {
        python -m venv .venv
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
}
& ".\.venv\Scripts\python" -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& ".\.venv\Scripts\python" -m pip install -e ".[dev]"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "已生成 .env，请填写 DEEPSEEK_API_KEY（或 MODEL_API_KEY）后继续。"
} else {
    Write-Host ".env 已存在，跳过。"
}
Write-Host "完成。启动：.\.venv\Scripts\streamlit run app.py"
