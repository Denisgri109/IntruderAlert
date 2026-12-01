import json
import os
import time
import paho.mqtt.client as mqtt
from dotenv import load_dotenv
from gpiozero import MotionSensor, DigitalInputDevice, Buzzer, LED

load_dotenv()

MQTT_BROKER = os.getenv("MQTT_BROKER", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USER", "")
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "")
READINGS_TOPIC = "intruderalert/readings"
CONTROL_TOPIC = "intruderalert/alarm"

motion_sensor = MotionSensor(23)
light_sensor = DigitalInputDevice(17, pull_up=True)
buzzer = Buzzer(24, active_high=False)
alarm_led = LED(25)


def read_sensors():
    return {
        "motion": motion_sensor.is_active,
        "light_level": light_sensor.value,
    }


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code == 0:
        print("Successfully connected to Intruder Alert MQTT broker!")
        client.subscribe(CONTROL_TOPIC)
    else:
        print(f"Connection failed ({reason_code}). Retrying...")


def on_message(client, userdata, msg):
    try:
        action = json.loads(msg.payload).get("action")
    except (ValueError, AttributeError) as e:
        print(f"Command error: {e}")
        return

    if action == "sound":
        buzzer.on()
        alarm_led.blink(on_time=0.3, off_time=0.3)
    elif action == "stop":
        buzzer.off()
        alarm_led.off()


def main():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    if MQTT_USER and MQTT_PASSWORD:
        client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    if MQTT_PORT == 8883:
        client.tls_set()
    client.on_connect = on_connect
    client.on_message = on_message

    print(f"Connecting to {MQTT_BROKER}:{MQTT_PORT}...")

    client.connect_async(MQTT_BROKER, MQTT_PORT)
    client.loop_start()

    try:
        while True:
            client.publish(READINGS_TOPIC, json.dumps(read_sensors()))
            time.sleep(1)
    finally:
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopping sensors...")
    finally:
        buzzer.off()
        alarm_led.off()
