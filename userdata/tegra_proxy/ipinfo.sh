#!/bin/bash
echo "========== 控制域当前信息 =========="
SSID=$(sudo -n wpa_cli -i wlx002e2d821d72 status 2>/dev/null | grep "^ssid=" | cut -d= -f2)
echo "WiFi: ${SSID:-unknown}"
IP=$(ip addr show wlx002e2d821d72 2>/dev/null | grep "inet " | awk "{print \$2}" | cut -d/ -f1)
echo "IP:   $IP"
echo "-------------------------------------"
echo "高德:   http://$IP:5080/gaode/"
echo "Carrot: http://$IP:7000/"
echo "域控:   http://$IP:8080/"
echo "===================================="
