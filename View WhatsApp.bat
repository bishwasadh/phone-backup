@echo off
cd /d "%~dp0"
python -c "import Whatsapp_Chat_Exporter, javaobj, Crypto" 2>nul || python -m pip install "whatsapp-chat-exporter[crypt15]==0.13.1"
python whatsapp_viewer.py
pause
