# Telegram ta'lim boti

Talabalar mavzularni o'qiydi va test yechadi. Admin mavzu va savollarni bot orqali kiritadi.

## Mahalliy ishga tushirish

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # BOT_TOKEN, ADMIN_IDS, DATABASE_URL ni yozing
python bot.py
```

## Admin buyruqlari

Mavzu qo'shish:
```
/addtopic Algebra asoslari
Bu yerga mavzu matni yoziladi...
```

Savollar qo'shish (bloklar bo'sh qator bilan ajratiladi):
```
/addquestions Algebra asoslari
Savol: 2 + 2 nechaga teng?
A) 3
B) 4
C) 5
D) 6
Javob: B
Izoh: 2 + 2 = 4

Savol: x^2 ning hosilasi?
A) x
B) 2x
C) x^2
D) 2
Javob: B
```

## Hostingga joylash (Render, bepul)

1. Kodni GitHub repozitoriyga yuklang (`.env` yuborilmaydi).
2. Render.com da **New → Web Service** tanlang, reponi ulang.
3. Build command: `pip install -r requirements.txt`
4. Start command: `python bot.py`
5. **Environment** bo'limida `BOT_TOKEN`, `ADMIN_IDS`, `DATABASE_URL` (Neon ulanish manzili) ni kiriting.

Ma'lumotlar Neon PostgreSQL da saqlanadi, shuning uchun hosting o'chsa ham savollar va natijalar yo'qolmaydi.
Eslatma: bepul web servislar bir muddat ishlatilmasa uyquga ketishi mumkin. Ishonchli ishlash uchun keyingi bosqichda ma'lumotlarni Neon yoki Supabase (bepul PostgreSQL) ga ko'chirish tavsiya etiladi.
