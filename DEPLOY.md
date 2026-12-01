# Deploy on Streamlit Community Cloud (GitHub)

## 1. Put the code on GitHub  (run inside the smt_live folder)
    git init
    git add .
    git commit -m "SMT live dashboard"
    git branch -M main
    # create an EMPTY repo on github.com first (choose Private), then:
    git remote add origin https://github.com/<your-username>/<repo-name>.git
    git push -u origin main
Check on GitHub that .streamlit/secrets.toml and any token file are NOT there (.gitignore blocks them).

## 2. Deploy
1. Go to https://share.streamlit.io and sign in with GitHub.
2. New app -> pick your repo -> Branch: main -> Main file path: dashboard.py
3. Advanced settings -> Secrets: paste the 3 lines from .streamlit/secrets.toml.example with your real values.
4. Deploy.

## 3. Update later
    git add . && git commit -m "update" && git push
The app redeploys by itself.

## Things to know
* Free apps go to sleep after ~12 h without visitors. While asleep NOTHING runs, so no Telegram alerts.
  For reliable alerts all day, run `python smt_engine.py --feed upstox` on a PC/VPS that stays on
  during 9:15-15:30, and do NOT put the Telegram secrets in Streamlit Cloud (then the cloud dashboard
  is view-only and you get no duplicate alerts).
* The cloud disk is wiped on restart/redeploy, so trade_history.csv (live calendar log) resets there.
  Backtest calendar still works. The headless engine on your own PC keeps the file.
* Upstox tokens: an access token expires daily, an analytics token lasts longer. Update Secrets when it expires.
* Price and signals only update during market hours (Mon-Fri 9:15-15:30 IST).
