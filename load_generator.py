import urllib.request
import json
import time
import random
import threading
import sys

# --- CONFIGURATION ---
BOOKING_URL = "http://localhost:8001/bookings"
USER_INJECT_URL = "http://localhost:8003/inject/db-fail"
PAYMENT_INJECT_URL = "http://localhost:8002/inject/timeout"
BOOKING_INJECT_URL = "http://localhost:8001/inject/memory-leak"

USER_RESET_URL = "http://localhost:8003/reset"
PAYMENT_RESET_URL = "http://localhost:8002/reset"
BOOKING_RESET_URL = "http://localhost:8001/reset"

# Traffic control
traffic_active = False
traffic_thread = None
stop_event = threading.Event()

def http_post(url, payload=None):
    try:
        data = json.dumps(payload).encode("utf-8") if payload is not None else b""
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        # Using a higher timeout to accommodate simulated latency
        with urllib.request.urlopen(req, timeout=15.0) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err_data = json.loads(e.read().decode("utf-8"))
        except Exception:
            err_data = e.reason
        return e.code, {"error": err_data}
    except Exception as e:
        return 500, {"error": str(e)}

def traffic_generator_loop():
    print("\n[+] Background traffic generator started.")
    while not stop_event.is_set():
        # Pick a random user_id between 1 and 3 (3 has status suspended, 1 and 2 are active)
        user_id = random.choice([1, 2, 3])
        amount = round(random.uniform(10.0, 500.0), 2)
        
        payload = {"user_id": user_id, "amount": amount}
        
        status, response = http_post(BOOKING_URL, payload)
        
        timestamp = time.strftime("%H:%M:%S")
        if status == 200:
            print(f"[{timestamp}] Booking SUCCESS: User={user_id}, Txn={response['payment']['transaction_id']}")
        elif status == 400 or status == 404:
            print(f"[{timestamp}] Booking FAILED (Expected client error): Status={status}, Message={response.get('detail')}")
        else:
            print(f"[{timestamp}] Booking ERROR (Incident occurring!): Status={status}, Message={response}")
            
        # Sleep randomly between 1.0 and 2.5 seconds to simulate organic load
        time.sleep(random.uniform(1.0, 2.5))

def start_traffic():
    global traffic_active, traffic_thread
    if traffic_active:
        print("[!] Traffic is already running.")
        return
    stop_event.clear()
    traffic_active = True
    traffic_thread = threading.Thread(target=traffic_generator_loop, daemon=True)
    traffic_thread.start()
    print("[+] Traffic generator enabled.")

def stop_traffic():
    global traffic_active
    if not traffic_active:
        print("[!] Traffic is not running.")
        return
    stop_event.set()
    if traffic_thread:
        traffic_thread.join()
    traffic_active = False
    print("[-] Traffic generator stopped.")

def inject_db_failure():
    print("\n[!] Injecting Database Connection Failure into user-service...")
    status, res = http_post(USER_INJECT_URL)
    print(f"Response (Status {status}): {res}")

def inject_timeout_failure():
    # Setting 8s latency so booking-service (5s timeout) times out
    print("\n[!] Injecting Timeout (8s latency) into payment-service...")
    status, res = http_post(PAYMENT_INJECT_URL, {"seconds": 8.0})
    print(f"Response (Status {status}): {res}")

def inject_memory_leak():
    print("\n[!] Injecting Memory Leak background loop into booking-service...")
    status, res = http_post(BOOKING_INJECT_URL)
    print(f"Response (Status {status}): {res}")

def reset_all_services():
    print("\n[+] Resetting all service states to healthy...")
    status_u, res_u = http_post(USER_RESET_URL)
    status_p, res_p = http_post(PAYMENT_RESET_URL)
    status_b, res_b = http_post(BOOKING_RESET_URL)
    
    print(f" - user-service reset (Status {status_u}): {res_u}")
    print(f" - payment-service reset (Status {status_p}): {res_p}")
    print(f" - booking-service reset (Status {status_b}): {res_b}")
    print("[+] All systems restored to healthy.")

def print_menu():
    print("\n" + "="*50)
    print("  AIOPS RCA SIMULATOR - INTERACTIVE CONTROL PANEL")
    print("="*50)
    print(f" Traffic Generator Status: {'[RUNNING]' if traffic_active else '[STOPPED]'}")
    print("-"*50)
    print(" 1. Start continuous background traffic")
    print(" 2. Stop background traffic")
    print(" 3. Inject DB Connection Failure (user-service)")
    print(" 4. Inject Latency Timeout (payment-service)")
    print(" 5. Inject Memory Leak (booking-service)")
    print(" 6. Reset all services to HEALTHY")
    print(" 0. Exit simulator")
    print("="*50)

def main():
    while True:
        print_menu()
        try:
            choice = input("Enter your choice: ").strip()
            if choice == "1":
                start_traffic()
            elif choice == "2":
                stop_traffic()
            elif choice == "3":
                inject_db_failure()
            elif choice == "4":
                inject_timeout_failure()
            elif choice == "5":
                inject_memory_leak()
            elif choice == "6":
                reset_all_services()
            elif choice == "0":
                stop_traffic()
                print("\n[+] Exiting. Goodbye!")
                sys.exit(0)
            else:
                print("[!] Invalid choice. Please try again.")
        except KeyboardInterrupt:
            stop_traffic()
            print("\n[+] Force exiting. Goodbye!")
            sys.exit(0)
        except Exception as e:
            print(f"[!] Error: {e}")

if __name__ == "__main__":
    main()
