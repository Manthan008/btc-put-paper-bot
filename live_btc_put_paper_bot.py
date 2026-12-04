name: Live BTC Put Paper Trade (Dec 4)

on:
  workflow_dispatch:

jobs:
  run-paper-bot:
    runs-on: ubuntu-latest
    timeout-minutes: 210

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.11'

      - name: Install dependencies
        run: pip install requests pandas numpy

      - name: Run Live BTC Put Paper Bot (9:08 PM to 12:00 AM IST)
        run: python -u live_btc_put_paper_bot.py

      - name: Upload Paper Trade CSV Log
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: dec04-paper-trade-log
          path: dec04_btc_put_paper_log.csv
          if-no-files-found: ignore