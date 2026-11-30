@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo  星智 Cube 电视直播转码服务
echo  监听端口: 1906
echo  直播源: %TV_PLAYLIST_URL%（未设置则用 tv_server.py 里的默认值）
echo ============================================
echo.
python tv_server.py
if errorlevel 1 (
  echo.
  echo 启动失败，请确认已安装 Python 3 和 ffmpeg。
  echo 可运行: python -m pip install imageio-ffmpeg
)
pause
