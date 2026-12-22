#!/bin/bash
PLIST="$HOME/Library/LaunchAgents/local.signal-bot.plist"
launchctl unload "$PLIST" 2>/dev/null && rm -f "$PLIST" && echo "Автозапуск выключен."
