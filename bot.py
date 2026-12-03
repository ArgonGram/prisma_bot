import os
import hmac
import hashlib
import urllib.parse
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton
from openai import AsyncOpenAI
import uvicorn
import asyncio

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "ТВОЙ_ТОКЕН_ОТ_BOTFATHER")
AI_API_KEY = os.getenv("AI_API_KEY", "ТВОЙ_API_КЛЮЧ")
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://openrouter.ai/api/v1") # или другой совместимый API
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://твой-домен.amvera.io")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
app = FastAPI()
ai_client = AsyncOpenAI(api_key=AI_API_KEY, base_url=AI_BASE_URL)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Простая память диалогов в RAM (для продакшена лучше заменить на SQLite/Redis)
user_histories: dict[int, list[dict]] = {}

SYSTEM_PROMPT = (
    "Ты умный, лаконичный и дружелюбный ИИ-ассистент в Telegram. "
    "Отвечай по делу, проверяй факты и используй актуальные данные."
)

# --- ПРОВЕРКА ПОДЛИННОСТИ MINI APP ---
def verify_telegram_webapp(init_data: str) -> dict:
    parsed = dict(urllib.parse.parse_qsl(init_data))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="No hash")
    
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    
    if calculated_hash != received_hash:
        raise HTTPException(status_code=403, detail="Invalid signature")
    return parsed

# --- ЛОГИКА БОТА В ЧАТЕ ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Открыть AI Студию (Mini App)", web_app=WebAppInfo(url=WEBAPP_URL))]
    ])
    await message.answer(
        "Привет! Я твой AI-ассистент. Можешь просто писать мне сюда вопросы, "
        "заказать картинку командой `/img описание` или открыть полноценное приложение по кнопке ниже:",
        reply_markup=kb,
        parse_mode="Markdown"
    )

@dp.message(Command("img"))
async def cmd_img(message: types.Message):
    prompt = message.text.replace("/img", "").strip()
    if not prompt:
        return await message.answer("Напиши запрос после команды, например: `/img киберпанк город ночью`", parse_mode="Markdown")
    
    wait_msg = await message.answer("🎨 Генерирую изображение...")
    try:
        resp = await ai_client.images.generate(
            model="black-forest-labs/flux-1.1-pro", # или dall-e-3 / imagen
            prompt=prompt,
            size="1024x1024"
        )
        image_url = resp.data[0].url
        await message.answer_photo(photo=image_url, caption=f"✨ Запрос: *{prompt}*", parse_mode="Markdown")
        await wait_msg.delete()
    except Exception as e:
        await wait_msg.edit_text(f"Ошибка генерации: {e}")

@dp.message()
async def handle_chat(message: types.Message):
    if not message.text:
        return
    uid = message.from_user.id
    history = user_histories.setdefault(uid, [{"role": "system", "content": SYSTEM_PROMPT}])
    history.append({"role": "user", "content": message.text})
    
    # Оставляем последние 10 сообщений для контекста
    if len(history) > 11:
        history = [history[0]] + history[-10:]
        user_histories[uid] = history

    sent_msg = await message.answer("⏳ Думаю...")
    full_reply = ""
    chunk_counter = 0

    try:
        # Используем модель с веб-поиском для достоверности (например, perplexity/sonar или аналог)
        stream = await ai_client.chat.completions.create(
            model="perplexity/sonar", 
            messages=history,
            stream=True
        )
        async for chunk in stream:
            delta = chunk.choices[0].delta.content or ""
            full_reply += delta
            chunk_counter += 1
            # Обновляем сообщение каждые ~25 токенов, чтобы не словить флуд-лимит Telegram
            if chunk_counter % 25 == 0 and full_reply.strip():
                try:
                    await sent_msg.edit_text(full_reply + " ▌")
                except Exception:
                    pass

        await sent_msg.edit_text(full_reply)
        history.append({"role": "assistant", "content": full_reply})
    except Exception as e:
        await sent_msg.edit_text(f"Произошла ошибка: {e}")

# --- API ДЛЯ MINI APP ---
class ChatRequest(BaseModel):
    prompt: str
    mode: str = "general"

class ImageRequest(BaseModel):
    prompt: str
    size: str = "1024x1024"

@app.post("/api/chat")
async def webapp_chat(req: ChatRequest, x_telegram_init_data: str = Header(default="")):
    # В продакшене раскомментируй строку ниже для защиты от чужих запросов:
    # verify_telegram_webapp(x_telegram_init_data)
    
    sys_prompts = {
        "general": SYSTEM_PROMPT,
        "coder": "Ты опытный программист. Давай чистый рабочий код с краткими пояснениями.",
        "creative": "Ты креативный автор. Пиши ярко, образно и нестандартно."
    }
    resp = await ai_client.chat.completions.create(
        model="perplexity/sonar",
        messages=[
            {"role": "system", "content": sys_prompts.get(req.mode, SYSTEM_PROMPT)},
            {"role": "user", "content": req.prompt}
        ]
    )
    return {"reply": resp.choices[0].message.content}

@app.post("/api/image")
async def webapp_image(req: ImageRequest, x_telegram_init_data: str = Header(default="")):
    # verify_telegram_webapp(x_telegram_init_data)
    resp = await ai_client.images.generate(
        model="black-forest-labs/flux-1.1-pro",
        prompt=req.prompt,
        size=req.size
    )
    return {"url": resp.data[0].url}

# --- ЗАПУСК БОТА И СЕРВЕРА ВМЕСТЕ ---
async def main():
    config = uvicorn.Config(app, host="0.0.0.0", port=8000)
    server = uvicorn.Server(config)
    await asyncio.gather(
        dp.start_polling(bot),
        server.serve()
    )

if __name__ == "__main__":
    asyncio.run(main())
  
