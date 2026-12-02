@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo 先在 GitHub 上新建一个空仓库（Public，不要勾选 README），然后把这个仓库的地址粘贴到下面。
echo 地址形如：https://github.com/你的用户名/flight-watch.git
echo.
set /p URL="仓库地址: "
if "%URL%"=="" (
  echo 没输入地址，退出。
  pause
  exit /b 1
)
git remote remove origin 2>nul
git remote add origin "%URL%"
git push -u origin main
echo.
echo 如果上面显示成功，回到 GitHub 仓库页面继续：Actions 允许 workflow、添加 PUSHPLUS_TOKEN、Settings - Pages 选 main /docs。
pause