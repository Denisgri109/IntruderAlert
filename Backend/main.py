from pathlib import Path
from typing import Annotated
from contextlib import asynccontextmanager
import asyncio
import json
import time
import os
import jwt
import paho.mqtt.client as mqtt
from dotenv import load_dotenv
from datetime import datetime, timedelta, timezone
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from pwdlib.hashers.bcrypt import BcryptHasher

from fastapi import FastAPI, Request, HTTPException, status, Depends, Form
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.responses import RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from Database import models, schemas
from Database.database import AsyncSessionLocal, Base, engine, get_db

load_dotenv()

SECRET_KEY = os.environ["SECRET_KEY"]
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60

MQTT_BROKER = os.getenv("MQTT_BROKER", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USER", "")
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "")
READINGS_TOPIC = "intruderalert/readings"
CONTROL_TOPIC = "intruderalert/alarm"

@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    mqtt_client.user_data_set(asyncio.get_running_loop())
    mqtt_client.connect_async(MQTT_BROKER, MQTT_PORT)
    mqtt_client.loop_start()
    yield
    await engine.dispose()

app = FastAPI(
    title="Intruder Alert",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None
)

FRONTEND_DIRECTORY = Path(__file__).resolve().parent.parent / "Frontend"
app.mount("/static", StaticFiles(directory=FRONTEND_DIRECTORY), name="static")
templates = Jinja2Templates(directory=FRONTEND_DIRECTORY)

async def get_current_user(request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
    token = request.cookies.get("access_token")
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id_str = payload.get("sub")
        if not user_id_str:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token structure")

        user_id = int(user_id_str)
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Your login has expired, please log in again")

    result = await db.execute(select(models.User).where(models.User.id == user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


PI_TIMEOUT_SECONDS = 5

pi_state = {
    "online": False,
    "motion": False,
    "light_level": None,
    "last_seen": None,
}
last_reading = None


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code == 0:
        print("Connected to MQTT broker")
        client.subscribe(READINGS_TOPIC)
    else:
        print(f"Failed to connect to MQTT broker: {reason_code}")


def on_message(client, userdata, msg):
    global last_reading
    motion_before = pi_state["motion"]
    light_before = pi_state["light_level"]
    try:
        reading = json.loads(msg.payload)
        pi_state["motion"] = bool(reading.get("motion", False))
        pi_state["light_level"] = reading.get("light_level")
    except (ValueError, AttributeError):
        return
    if pi_state["motion"] and not motion_before:
        asyncio.run_coroutine_threadsafe(save_motion_alert(), userdata)
    if light_before is not None and pi_state["light_level"] != light_before and not pi_state["motion"]:
        asyncio.run_coroutine_threadsafe(save_light_alert(pi_state["light_level"]), userdata)
    pi_state["last_seen"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    last_reading = time.monotonic()


def pi_online():
    return last_reading is not None and time.monotonic() - last_reading < PI_TIMEOUT_SECONDS


mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
if MQTT_USER and MQTT_PASSWORD:
    mqtt_client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
if MQTT_PORT == 8883:
    mqtt_client.tls_set()
mqtt_client.on_connect = on_connect
mqtt_client.on_message = on_message


@app.get("/api/status", dependencies=[Depends(get_current_user)])
async def get_pi_status(db: Annotated[AsyncSession, Depends(get_db)]):
    result = await db.execute(select(models.Schedule))
    schedule = result.scalars().first()
    if not schedule:
        schedule = models.Schedule(mode="schedule", start_time="22:00", end_time="05:00")

    pi_state["online"] = pi_online()
    pi_state["mode"] = schedule.mode
    pi_state["armed"] = is_armed(schedule)
    return pi_state


@app.get("/api/alerts", response_model=list[schemas.AlertResponse], dependencies=[Depends(get_current_user)])
async def get_alerts(db: Annotated[AsyncSession, Depends(get_db)]):
    result = await db.execute(select(models.Alert).order_by(models.Alert.id.desc()).limit(20))
    alerts = result.scalars().all()
    return alerts


@app.get("/", include_in_schema=False, name="home")
async def home(request: Request):
    return templates.TemplateResponse(request, "index.html", {"title": "Home"})


@app.get("/login", include_in_schema=False, name="login")
async def login_page(request: Request):
    return templates.TemplateResponse(request, "Login.html", {"title": "Login"})


@app.get("/register", include_in_schema=False, name="register")
async def register_page(request: Request):
    return templates.TemplateResponse(request, "Register.html", {"title": "Register"})


@app.get("/dashboard", include_in_schema=False, name="dashboard")
async def dashboard_page(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[models.User, Depends(get_current_user)],
):
    result = await db.execute(select(models.Schedule))
    schedule = result.scalars().first()

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {"title": "Dashboard", "user": current_user, "schedule": schedule},
    )


async def get_or_create_schedule(db: AsyncSession):
    result = await db.execute(select(models.Schedule))
    schedule = result.scalars().first()
    if not schedule:
        schedule = models.Schedule()
        db.add(schedule)
    return schedule


def is_armed(schedule: models.Schedule):
    if schedule.mode == "on":
        return True
    if schedule.mode == "off":
        return False
    start = datetime.strptime(schedule.start_time, "%H:%M").time()
    end = datetime.strptime(schedule.end_time, "%H:%M").time()
    now = datetime.now().time()
    if start < end:
        return start <= now < end
    return now >= start or now < end


async def save_motion_alert():
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(models.Schedule))
        schedule = result.scalars().first()
        if not schedule:
            schedule = models.Schedule(mode="schedule", start_time="22:00", end_time="05:00")
        if not is_armed(schedule):
            return

        new_alert = models.Alert(
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            alert_type="motion",
            message="Motion detected while the alarm was armed",
            buzzer_triggered=1,
        )
        db.add(new_alert)
        await db.commit()
        mqtt_client.publish(CONTROL_TOPIC, json.dumps({"action": "sound"}))


async def save_light_alert(light_level):
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(models.Schedule))
        schedule = result.scalars().first()
        if not schedule:
            schedule = models.Schedule(mode="schedule", start_time="22:00", end_time="05:00")
        if not is_armed(schedule):
            return

        message = "Light turned on with no movement"
        if not light_level:
            message = "Light turned off with no movement"
        new_alert = models.Alert(
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            alert_type="light",
            message=message,
        )
        db.add(new_alert)
        await db.commit()


@app.post("/api/mode")
async def save_mode(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[models.User, Depends(get_current_user)],
    mode: str = Form(...),
):
    if mode not in ("schedule", "on", "off"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Mode must be schedule, on or off")

    schedule = await get_or_create_schedule(db)
    schedule.mode = mode
    await db.commit()
    return {"status": "ok", "mode": mode}


@app.post("/api/schedule")
async def save_schedule(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[models.User, Depends(get_current_user)],
    start_time: str = Form(...),
    end_time: str = Form(...),
):
  
    try:
        datetime.strptime(start_time, "%H:%M")
        datetime.strptime(end_time, "%H:%M")
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Times must be in HH:MM format")

    if start_time == end_time:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Start and end time can't be the same")

    schedule = await get_or_create_schedule(db)
    schedule.start_time = start_time
    schedule.end_time = end_time
    await db.commit()
    return {"status": "ok", "start_time": start_time, "end_time": end_time}


@app.post("/api/alarm")
async def control_alarm(
    current_user: Annotated[models.User, Depends(get_current_user)],
    action: str = Form(...),
):
    if action not in ("sound", "stop"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Action must be sound or stop")

    if not pi_online():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Raspberry Pi is not connected")

    mqtt_client.publish(CONTROL_TOPIC, json.dumps({"action": action}))
    return {"status": "ok", "action": action}


@app.post("/api/alert/{alert_id}/acknowledge", dependencies=[Depends(get_current_user)])
async def acknowledge_alert(alert_id: int, db: Annotated[AsyncSession, Depends(get_db)]):
    result = await db.execute(select(models.Alert).where(models.Alert.id == alert_id))
    alert = result.scalars().first()
    if not alert:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert not found")

    alert.acknowledged = 1
    await db.commit()
    await db.refresh(alert)
    return alert


def create_access_token(user_id: int):
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode({"sub": str(user_id), "exp": expire}, SECRET_KEY, algorithm=ALGORITHM)

@app.post("/register", include_in_schema=False)
async def register_user(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    username: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    passwordConfirmation: str = Form(...),
):
    if password != passwordConfirmation:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password doesn't match")

    if not 3 <= len(username) <= 20:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Username must be 3 to 20 characters")

    if len(password) < 6:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password must be at least 6 characters")

    result = await db.execute(select(models.User).where((models.User.email == email) | (models.User.username == username)))
    existing_user = result.scalars().first()
    if existing_user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Email or Username already exists")

    hashed_password = get_password_hash(password)
    new_user = models.User(username=username, email=email, password_hash=hashed_password)
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)

    response = RedirectResponse(url="/dashboard", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(key="access_token", value=create_access_token(new_user.id), httponly=True, secure=True, samesite="lax")
    return response

@app.post("/login", include_in_schema=False)
async def login_user(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    email: str = Form(...),
    password: str = Form(...),
):
    result = await db.execute(select(models.User).where(models.User.email == email))
    user = result.scalars().first()
    if not user or not verify_password(password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Wrong email or password",
        )

    response = RedirectResponse(url="/dashboard", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(key="access_token", value=create_access_token(user.id), httponly=True, secure=True, samesite="lax")
    return response

@app.get("/logout", include_in_schema=False, name="logout")
async def logout_user():
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie("access_token")
    return response

@app.get("/api/user/{user_id}", response_model=schemas.UserResponse)
async def get_user(user_id: int, db: Annotated[AsyncSession, Depends(get_db)], current_user: Annotated[models.User, Depends(get_current_user)]):
    if current_user.id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to view this account")

    result = await db.execute(select(models.User).where(models.User.id == user_id))
    user = result.scalars().first()
    if user:
        return user
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")


password_hash = PasswordHash((Argon2Hasher(), BcryptHasher()))


def get_password_hash(password: str) -> str:
    return password_hash.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return password_hash.verify(plain_password, hashed_password)


@app.exception_handler(StarletteHTTPException)
async def general_http_exception_handler(request: Request, exception: StarletteHTTPException):
    if request.url.path.startswith("/api"):
        return await http_exception_handler(request, exception)
    message = exception.detail if exception.detail else "An error occurred. Please check your request and try again"
    return templates.TemplateResponse(
        request,
        "error.html",
        {"status_code": exception.status_code, "title": exception.status_code, "message": message},
        status_code=exception.status_code,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exception: RequestValidationError):
    if request.url.path.startswith("/api"):
        return await request_validation_exception_handler(request, exception)
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "status_code": status.HTTP_422_UNPROCESSABLE_CONTENT,
            "title": status.HTTP_422_UNPROCESSABLE_CONTENT,
            "message": "Invalid request. Please check your input and try again",
        },
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
    )
