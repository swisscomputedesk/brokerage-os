#!/usr/bin/env bash
# notify.sh "text": tell the owner something. Replace with your own chat, mail or push command.
echo "$(date -Is) $*" >> "${BOS_DATA:-$HOME/brokerage-os-data}/notify.log"
