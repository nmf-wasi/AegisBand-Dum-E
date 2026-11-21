import json, time
import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

sub = mqtt.Client(CallbackAPIVersion.VERSION2)
pub = mqtt.Client(CallbackAPIVersion.VERSION2)

TOPIC = "aegisband/test/accel"
got = []


def on_message(c, userdata, msg):
    got.append(json.loads(msg.payload))


sub.on_message = on_message
sub.connect("127.0.0.1", 1883)
sub.subscribe(TOPIC, qos=0)
sub.loop_start()

pub.connect("127.0.0.1", 1883)
pub.loop_start()
time.sleep(0.5)

sent = {"t": [0.00, 0.02], "x": [0.1, 0.2], "y": [0.0, 0.0], "z": [9.8, 9.7]}
pub.publish(TOPIC, json.dumps(sent), qos=0)
time.sleep(0.5)

print("received:", got)
assert got and got[0] == sent, "round trip FAILED"
print("OK")
