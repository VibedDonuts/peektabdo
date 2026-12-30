---
name: Bug report
about: Report a reproducible bug in PeekTabDo
title: "[Bug]: "
labels: bug
---

## Description
A clear and concise description of what happened.

## Steps to Reproduce
1. ...
2. ...
3. ...

## Expected Behavior
What you expected to happen.

## Environment
- OS / Distro: (e.g. Linux Mint 27)
- Desktop / Compositor: (e.g. Cinnamon 6.8 Wayland)
- Python version:
- PeekTabDo version / commit:

## Logs (if relevant)
```text
systemctl --user status peektabdo-daemon peektabdo-ui --no-pager
journalctl --user -u peektabdo-daemon -u peektabdo-ui -n 50 --no-pager
```
