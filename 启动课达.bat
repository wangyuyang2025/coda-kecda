@echo off
chcp 65001 >nul
cd /d "%~dp0"
docker info >nul || (echo 请先启动 Docker Desktop & pause & exit /b 1)
docker compose up -d --build --wait --wait-timeout 120 || (pause & exit /b 1)
for /f "delims=" %%u in ('docker compose exec -T coda printenv CODA_ORIGIN') do start "" "%%u"
docker compose exec coda python deploy/service.py setup
if errorlevel 1 pause
