import signal
import threading

from message_engine import MessageEngine

stop_event = threading.Event()

def request_stop(signum, frame):
    stop_event.set()

signal.signal(signal.SIGTERM, request_stop)
signal.signal(signal.SIGINT, request_stop)

if __name__ == "__main__":
    engine = MessageEngine()
    engine.run_forever(stop_event=stop_event)
