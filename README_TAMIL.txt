MYCINI AUTO POST BOT

இந்த ZIP-ல் உள்ளவை:
- bot.py : Telegram Bot code
- requirements.txt : Python packages
- render.yaml : Render deploy config

Render-ல் அமைக்க வேண்டிய Environment Variables:
1. BOT_TOKEN = BotFather-ல் பெற்ற Bot Token
2. TMDB_API_KEY = உங்கள் TMDB API Key
3. CHANNEL_ID = Channel username அல்லது -100... ID
4. ADMIN_ID = உங்கள் Telegram numeric user ID

முக்கிய அமைப்புகள்:
1. Bot-ஐ source group-ல் add செய்யவும்.
2. Bot-ஐ destination channel-ல் Admin ஆக்கி Post Messages permission கொடுக்கவும்.
3. Group-ல் bot எல்லா message-களையும் படிக்க வேண்டுமெனில் BotFather-ல் /setprivacy -> Disable செய்யவும்.
4. Render-ல் Web Service உருவாக்கி இந்த GitHub repository-ஐ deploy செய்யவும்.
5. /posts command மூலம் Post Manager திறக்கவும்.

பயன்பாடு:
- Group-ல் Movie / Web Series விவரங்கள் மற்றும் download links உள்ள text-ஐ அனுப்பவும்.
- Bot Pending-ல் சேர்க்கும்.
- /posts -> Movies / Web Series, Previous / Next, Preview Post, Edit Post, Approve, Reject, Refresh.
- Approve செய்தால் மட்டும் destination channel-ல் publish ஆகும்.
- Download links inline buttons ஆக வரும்.
- TMDB poster கிடைத்தால் preview/post-ல் சேர்க்கப்படும்.
- EP(09-12) போன்ற combined episode range இருந்தால் #SingleFile சேர்க்கப்படும்.

கவனிக்க:
- Render Free service தூங்கலாம்; 24/7 uptime உறுதி இல்லை.
- Render Free filesystem நிரந்தர storage அல்ல. Service restart/deploy ஆனால் pending_posts.json இழக்கப்படலாம்.
- TMDB search first matching result-ஐ பயன்படுத்தும்; தவறான poster வந்தால் தற்போது manual poster upload flow இதில் சேர்க்கப்படவில்லை.
- இந்த code text posts-ஐ process செய்கிறது. Telegram-ல் photo caption மட்டும் அனுப்பினால், அந்த caption-ஐ text ஆக எடுத்துப் process செய்ய வேண்டிய கூடுதல் handler தேவை.
- பாதுகாப்புக்காக Bot Token/API key-ஐ யாரிடமும் பகிர வேண்டாம்.
