import os
import hmac
import hashlib
import urllib.parse
import asyncio
import base64
import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile
from openai import AsyncOpenAI

# --- БЕСПЛАТНЫЕ КЛЮЧИ ИЗ ПЕРЕМЕННЫХ AMVERA ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
MISTRAL_API_KEY = os.getenv("MISTRAL_API_KEY", "")
CF_ACCOUNT_ID = os.getenv("CF_ACCOUNT_ID", "")
CF_API_TOKEN = os.getenv("CF_API_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://example.amvera.io")

TEXT_MODEL = "mistral-small-latest"
CF_IMAGE_MODEL = "@cf/black-forest-labs/flux-1-schnell"

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
app = FastAPI()

# Клиент для бесплатного Mistral AI
ai_client = AsyncOpenAI(
    api_key=MISTRAL_API_KEY,
    base_url="https://api.mistral.com/v1"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

user_histories: dict[int, list[dict]] = {}

SYSTEM_PROMPT = (
    "Ты Prisma — умный, лаконичный и дружелюбный ИИ-ассистент в Telegram. "
    "Отвечай чётко, по делу и на русском языке."
)


def verify_telegram_webapp(init_data: str) -> dict:
    if not init_data:
        raise HTTPException(status_code=401, detail="Empty initData")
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


# --- ГЕНЕРАЦИЯ КАРТИНОК ЧЕРЕЗ БЕСПЛАТНЫЙ CLOUDFLARE FLUX ---
async def generate_cf_image(prompt: str) -> bytes:
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{CF_IMAGE_MODEL}"
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}"}
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(url, headers=headers, json={"prompt": prompt})
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        if "application/json" in content_type:
            data = resp.json()
            b64_str = data["result"]["image"]
            return base64.b64decode(b64_str)
        return resp.content


# --- КОМАНДЫ БОТА В TELEGRAM ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Открыть Prisma Studio", web_app=WebAppInfo(url=WEBAPP_URL))]
    ])
    await message.answer(
        "Привет! Я *Prisma* — твой бесплатный AI-ассистент.\n\n"
        "• Пиши любые вопросы прямо сюда\n"
        "• Рисуй картинки командой `/img описание`\n"
        "• Открывай мини-приложение по кнопке ниже:",
        reply_markup=kb,
        parse_mode="Markdown"
    )


@dp.message(Command("clear"))
async def cmd_clear(message: types.Message):
    user_histories.pop(message.from_user.id, None)
    await message.answer("🧹 Память диалога очищена.")


@dp.message(Command("img"))
async def cmd_img(message: types.Message):
    prompt = message.text.replace("/img", "", 1).strip()
    if not prompt:
        return await message.answer("Напиши запрос после команды, например:\n`/img неоновая призма в космосе`", parse_mode="Markdown")

    wait_msg = await message.answer("🎨 Prisma рисует изображение...")
    try:
        img_bytes = await generate_cf_image(prompt)
        photo_file = BufferedInputFile(img_bytes, filename="prisma.png")
        await message.answer_photo(photo=photo_file, caption=f"✨ *{prompt}*", parse_mode="Markdown")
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

    if len(history) > 11:
        history = [history[0]] + history[-10:]
        user_histories[uid] = history

    sent_msg = await message.answer("⏳ Prisma думает...")
    full_reply = ""
    chunk_counter = 0

    try:
        stream = await ai_client.chat.completions.create(
            model=TEXT_MODEL,
            messages=history,
            stream=True
        )
        async for chunk in stream:
            delta = chunk.choices[0].delta.content or ""
            full_reply += delta
            chunk_counter += 1
            if chunk_counter % 25 == 0 and full_reply.strip():
                try:
                    await sent_msg.edit_text(full_reply + " ▌")
                except Exception:
                    pass

        await sent_msg.edit_text(full_reply)
        history.append({"role": "assistant", "content": full_reply})
    except Exception as e:
        await sent_msg.edit_text(f"Ошибка: {e}")


# --- ВЕБ-СЕРВЕР И API ДЛЯ MINI APP ---
class ChatRequest(BaseModel):
    prompt: str
    mode: str = "general"


class ImageRequest(BaseModel):
    prompt: str
    size: str = "1024x1024"


@app.get("/")
async def serve_webapp():
    return FileResponse("index.html")


@app.post("/api/chat")
async def webapp_chat(req: ChatRequest, x_telegram_init_data: str = Header(default="")):
    verify_telegram_webapp(x_telegram_init_data)

    sys_prompts = {
        "general": SYSTEM_PROMPT,
        "coder": "Ты опытный программист. Давай чистый рабочий код с краткими пояснениями.",
        "creative": "Ты креативный автор. Пиши ярко, образно и нестандартно."
    }
    resp = await ai_client.chat.completions.create(
        model=TEXT_MODEL,
        messages=[
            {"role": "system", "content": sys_prompts.get(req.mode, SYSTEM_PROMPT)},
            {"role": "user", "content": req.prompt}
        ]
    )
    return {"reply": resp.choices[0].message.content}


@app.post("/api/image")
async def webapp_image(req: ImageRequest, x_telegram_init_data: str = Header(default="")):
    verify_telegram_webapp(x_telegram_init_data)

    img_bytes = await generate_cf_image(req.prompt)
    b64_img = base64.b64encode(img_bytes).decode("utf-8")
    return {"url": f"data:image/png;base64,{b64_img}"}


async def main():
    config = uvicorn.Config(app, host="0.0.0.0", port=8000)
    server = uvicorn.Server(config)
    await asyncio.gather(
        dp.start_polling(bot),
        server.serve()
    )


if __name__ == "__main__":
    asyncio.run(main())
    
