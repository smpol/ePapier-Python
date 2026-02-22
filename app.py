import sys
import os
import time
import logging
import logging.handlers 
import socket
import requests
from threading import Lock, Thread, Event, get_ident
from queue import Queue, Empty
from playwright.sync_api import sync_playwright, Browser, Page
from PIL import Image
from io import BytesIO
from flask import Flask
from dotenv import load_dotenv
from lib.waveshare_epd import epd7in5_V2
# Playwright exceptions will be caught as generic Exception  
import signal
import psutil
from waitress import serve
import tempfile
import urllib3

# Disable SSL warnings for requests for localhost
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Load environment variables
load_dotenv()

# Configure logging to file and console, default level set to INFO
log_file_handler = logging.handlers.RotatingFileHandler(
    "app.log", maxBytes=5*1024*1024, backupCount=5)  # 5 MB per file, keep 5 backups
log_file_handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))

logging.basicConfig(level=logging.INFO, 
                    format='%(asctime)s - %(levelname)s - %(message)s',
                    handlers=[
                        log_file_handler,
                        logging.StreamHandler(sys.stdout)
                    ])

app = Flask(__name__)
shutdown_event = Event()  # Event to signal shutdown across threads
playwright = None  # Playwright instance
browser = None  # Persistent browser instance to keep it open continuously
browser_context = None  # Browser context for managing pages
playwright_worker_thread = None
playwright_worker_thread_id = None
playwright_task_queue = None
playwright_worker_lock = Lock()

def reset_browser_resources(reason=""):
    """Safely close Playwright resources before clearing globals."""
    global browser, browser_context, playwright

    if reason:
        logging.info("Resetting browser resources: %s", reason)

    if browser_context is not None:
        try:
            browser_context.close()
        except Exception as e:
            logging.warning("Error closing browser context during reset: %s", e)
        finally:
            browser_context = None

    if browser is not None:
        try:
            browser.close()
        except Exception as e:
            logging.warning("Error closing browser during reset: %s", e)
        finally:
            browser = None

    if playwright is not None:
        try:
            playwright.stop()
        except Exception as e:
            logging.warning("Error stopping Playwright during reset: %s", e)
        finally:
            playwright = None

def _playwright_worker_loop():
    """Run all Playwright sync API calls on one dedicated thread."""
    global playwright_worker_thread_id
    playwright_worker_thread_id = get_ident()
    logging.info("Playwright worker thread started (id=%s)", playwright_worker_thread_id)

    try:
        while not shutdown_event.is_set():
            try:
                task = playwright_task_queue.get(timeout=0.5)
            except Empty:
                continue

            if task is None:
                break

            error = None
            try:
                if task["kind"] == "capture":
                    _capture_and_display_impl(full_refresh=task["full_refresh"])
                elif task["kind"] == "reset":
                    reset_browser_resources(task.get("reason", "worker reset"))
            except Exception as e:
                error = e
            finally:
                task["error"] = error
                task["done"].set()
    finally:
        try:
            reset_browser_resources("playwright worker exit")
        except Exception as e:
            logging.warning("Error during Playwright worker final cleanup: %s", e)
        logging.info("Playwright worker thread exiting")

def ensure_playwright_worker():
    """Start the dedicated Playwright worker thread if it is not running."""
    global playwright_worker_thread, playwright_task_queue
    with playwright_worker_lock:
        if playwright_worker_thread is not None and playwright_worker_thread.is_alive():
            return

        playwright_task_queue = Queue()
        playwright_worker_thread = Thread(
            target=_playwright_worker_loop,
            name="playwright-worker",
            daemon=True,
        )
        playwright_worker_thread.start()

def _run_on_playwright_worker(kind, **kwargs):
    """Execute a task on the dedicated Playwright worker thread and wait for completion."""
    current_thread_id = get_ident()
    if current_thread_id == playwright_worker_thread_id:
        if kind == "capture":
            return _capture_and_display_impl(full_refresh=kwargs.get("full_refresh", False))
        if kind == "reset":
            return reset_browser_resources(kwargs.get("reason", "worker reset (direct)"))
        raise ValueError(f"Unknown worker task kind: {kind}")

    ensure_playwright_worker()
    done = Event()
    task = {"kind": kind, "done": done, "error": None}
    task.update(kwargs)
    playwright_task_queue.put(task)
    done.wait()
    if task["error"] is not None:
        raise task["error"]

def stop_playwright_worker():
    """Ask the worker to close Playwright resources on the owning thread and stop."""
    global playwright_worker_thread, playwright_task_queue, playwright_worker_thread_id

    with playwright_worker_lock:
        worker = playwright_worker_thread
        queue = playwright_task_queue

    if worker is None:
        return

    if worker.is_alive() and get_ident() != playwright_worker_thread_id and queue is not None:
        try:
            _run_on_playwright_worker("reset", reason="worker shutdown")
        except Exception as e:
            logging.warning("Error resetting Playwright on worker shutdown: %s", e)
        try:
            queue.put(None)
            worker.join(timeout=5)
        except Exception as e:
            logging.warning("Error stopping Playwright worker thread: %s", e)

    with playwright_worker_lock:
        playwright_worker_thread = None
        playwright_task_queue = None
        playwright_worker_thread_id = None

def has_running_asyncio_loop():
    """Return True when called inside a thread with an active asyncio loop."""
    try:
        import asyncio
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False

def log_open_fds(context=""):
    """Log the current number of open file descriptors with a context."""
    try:
        process = psutil.Process(os.getpid())
        if hasattr(process, 'num_fds'):
            num_fds = process.num_fds()
            logging.info(f"[{context}] Number of open file descriptors: {num_fds}")
        else:
            logging.info(f"[{context}] Cannot determine number of open file descriptors on this OS.")
    except Exception as e:
        logging.error(f"[{context}] Failed to log open file descriptors: {e}")

try:
    epd = epd7in5_V2.EPD()
    logging.info("E-paper display initialized successfully")
except Exception as e:
    logging.error("Failed to initialize e-paper display object: %s", e)
    sys.exit(1)

display_initialized = True
cleared_screen = True
use_second_flag = False
update_lock = Lock()

# Update intervals in seconds
quick_update_interval = 5  # 5 seconds for faster refresh
full_update_interval = 60 * 60  # 60 minutes
last_quick_update = time.time()
last_full_update = time.time()
second_screen_view = time.time() # Timestamp for second screen view toggle
seconds_change_interval = 300  # 5 minutes

# Cloudflare API credentials
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")
CLOUDFLARE_ZONE_ID = os.getenv("CLOUDFLARE_ZONE_ID")
CLOUDFLARE_RECORD_ID = os.getenv("CLOUDFLARE_RECORD_ID")
CLOUDFLARE_DOMAIN = os.getenv("CLOUDFLARE_DOMAIN")

# Initialize a single requests session
session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}",
    "Content-Type": "application/json"
})

def initialize_epaper():
    """Initialize and clear the e-paper display."""
    global display_initialized
    logging.info("Initializing e-paper display")
    log_open_fds("initialize_epaper - start")
    try:
        epd.init()
        epd.Clear()
        display_initialized = True
    except Exception as e:
        logging.error("Failed to initialize e-paper display: %s", e)
        display_initialized = False
    finally:
        log_open_fds("initialize_epaper - end")

initialize_epaper()

def cleanup():
    """Perform cleanup operations: clear and power down the display, close browser and session."""
    logging.info("Performing cleanup")
    log_open_fds("cleanup - start")
    try:
        epd.init()
        epd.Clear()
        epd.sleep()
        epd7in5_V2.epdconfig.module_exit()
    except Exception as e:
        logging.error("Error during display cleanup: %s", e)
    finally:
        stop_playwright_worker()
        reset_browser_resources("cleanup (fallback)")
        
        # Close requests session
        try:
            session.close()
            logging.info("Requests session closed")
        except Exception as e:
            logging.error("Error closing requests session: %s", e)
    log_open_fds("cleanup - end")

def clear_screen():
    """Clear the e-paper display."""
    logging.info("Clearing screen")
    log_open_fds("clear_screen - start")
    try:
        epd.init()
        epd.Clear()
        epd.sleep()
    except Exception as e:
        logging.error("Error clearing screen: %s", e)
    finally:
        log_open_fds("clear_screen - end")

def check_website():
    """Check if the website is accessible and return the status code."""
    try:
        response = requests.get("https://localhost/screen", timeout=60, verify=False)
        logging.info("Website status code: %s", response.status_code)
        return response.status_code == 200
    except requests.RequestException as e:
        return False

def get_browser():
    """Initialize and return a singleton instance of Playwright browser and page."""
    global playwright, browser, browser_context
    
    if browser is not None and browser_context is not None:
        try:
            # Check if browser is still alive
            if browser.is_connected():
                return browser_context
        except Exception as e:
            logging.warning("Browser session invalid, reinitializing: %s", e)
            reset_browser_resources("invalid browser session")

    logging.info("Initializing browser with Playwright")
    log_open_fds("get_browser - start")
    try:
        # Playwright sync API cannot run inside an active asyncio loop.
        if has_running_asyncio_loop():
            logging.error("Cannot use Playwright sync API inside running asyncio loop")
            return None
        
        logging.info("Starting Playwright...")
        playwright = sync_playwright().start()
        
        logging.info("Launching Chromium with memory optimizations for Raspberry Pi...")
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                '--no-sandbox',
                '--disable-gpu',
                '--disable-dev-shm-usage',  # Critical for low RAM
                '--single-process',  # Run in single process mode
                '--disable-software-rasterizer',
                '--disable-extensions',
                '--disable-plugins',
                '--disable-background-networking',
                '--disable-background-timer-throttling',
                '--disable-backgrounding-occluded-windows',
                '--disable-breakpad',
                '--disable-component-extensions-with-background-pages',
                '--disable-features=TranslateUI,BlinkGenPropertyTrees',
                '--disable-ipc-flooding-protection',
                '--disable-renderer-backgrounding',
                '--metrics-recording-only',
                '--mute-audio',
                '--no-first-run',
                '--disable-crash-reporter',
                '--disable-in-process-stack-traces',
                '--disable-logging',
                '--log-level=3',
                '--disable-javascript-harmony-shipping',
            ],
            # Use Playwright's bundled Chromium (more stable than system chromium)
            timeout=120000,  # 2 minute timeout for browser launch
        )
        
        logging.info("Creating browser context...")
        browser_context = browser.new_context(
            viewport={'width': 800, 'height': 480},  # 7.5inch e-Paper V2: 800×480
            ignore_https_errors=True,
        )
        
        # Don't set default timeout - let operations use their own timeouts
        logging.info("Browser initialized successfully with Playwright")
    except Exception as e:
        logging.error("Failed to initialize browser with Playwright: %s", e)
        # Clean up on failure
        reset_browser_resources("browser initialization failure")
    finally:
        log_open_fds("get_browser - end")
    return browser_context

# Browser will be initialized lazily when first needed (not at startup)
# This prevents blocking during startup on slow systems like Raspberry Pi
logging.info("Browser will be initialized on first use (lazy initialization)")

def get_local_ip():
    """Retrieve the local IP address of the machine."""
    logging.info("Getting local IP")
    log_open_fds("get_local_ip - start")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception as e:
        logging.error("Error getting local IP: %s", e)
        ip = "127.0.0.1"
    finally:
        s.close()
    log_open_fds("get_local_ip - end")
    return ip

def get_cloudflare_ip():
    """Retrieve the current IP address from Cloudflare DNS record."""
    logging.info("Retrieving IP from Cloudflare")
    log_open_fds("get_cloudflare_ip - start")
    url = f"https://api.cloudflare.com/client/v4/zones/{CLOUDFLARE_ZONE_ID}/dns_records/{CLOUDFLARE_RECORD_ID}"
    
    with requests.Session() as temp_session:
        temp_session.headers.update({
            "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}",
            "Content-Type": "application/json"
        })
        try:
            response = temp_session.get(url, timeout=10)
            response.raise_for_status()
            data = response.json()
            current_ip = data.get("result", {}).get("content")
            logging.info("Retrieved IP from Cloudflare: %s", current_ip)
        except requests.RequestException as e:
            logging.error("Request exception while retrieving IP from Cloudflare: %s", e)
            current_ip = None
    log_open_fds("get_cloudflare_ip - end")
    return current_ip

def update_cloudflare_dns(ip):
    """Update Cloudflare DNS record with the given IP address, unless IP is 127.0.0.1."""
    logging.info("Updating Cloudflare DNS")
    log_open_fds("update_cloudflare_dns - start")
    if ip == "127.0.0.1":
        logging.info("Local IP is 127.0.0.1; skipping Cloudflare update.")
        return

    url = f"https://api.cloudflare.com/client/v4/zones/{CLOUDFLARE_ZONE_ID}/dns_records/{CLOUDFLARE_RECORD_ID}"
    data = {
        "type": "A",
        "name": CLOUDFLARE_DOMAIN,
        "content": ip,
        "ttl": 120,
        "comment": f"Updated by Python script on {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "proxied": False
    }

    try:
        response = session.put(url, json=data, timeout=10)
        response.raise_for_status()
        logging.info("Cloudflare DNS record updated successfully with IP: %s", ip)
    except requests.RequestException as e:
        logging.error("Request exception while updating Cloudflare DNS: %s", e)
    log_open_fds("update_cloudflare_dns - end")

def periodic_cloudflare_update():
    """Periodically check and update Cloudflare DNS record if IP changes."""
    logging.info("Starting periodic Cloudflare update")
    log_open_fds("periodic_cloudflare_update - start")
    while not shutdown_event.is_set():
        local_ip = get_local_ip()
        cloudflare_ip = get_cloudflare_ip()

        if local_ip != "127.0.0.1" and local_ip != cloudflare_ip:
            logging.info("IP mismatch or scheduled update, updating Cloudflare.")
            update_cloudflare_dns(local_ip)

        # Wait for the next update interval (10 minutes)
        for _ in range(600):
            if shutdown_event.is_set():
                break
            time.sleep(1)
    log_open_fds("periodic_cloudflare_update - end")

def capture_and_display(full_refresh=False):
    # Always run Playwright sync API on a single dedicated worker thread.
    _run_on_playwright_worker("capture", full_refresh=full_refresh)

def _capture_and_display_impl(full_refresh=False):
    global display_initialized, second_screen_view, use_second_flag, browser_context, browser, playwright
    if shutdown_event.is_set():
        return

    logging.info("Capturing and displaying")
    log_open_fds("capture_and_display - start")
    current_ip = get_local_ip()

    # Logic to toggle between second=true and normal view every 5 minutes
    if use_second_flag and (time.time() - second_screen_view > seconds_change_interval):
        second_screen_view = time.time()
        use_second_flag = False
    elif not use_second_flag and (time.time() - second_screen_view > seconds_change_interval):
        second_screen_view = time.time()
        use_second_flag = True

    url = f"https://localhost/screen?ip={current_ip}"
    if use_second_flag:
        url += "&second=true"

    max_retries = 3
    retry_count = 0

    while retry_count < max_retries:
        screenshot_io = None
        image = None
        page = None
        try:
            logging.info("Refreshing page content for screenshot capture")
            
            # Get browser context (initializes if needed)
            context = get_browser()
            if context is None:
                raise RuntimeError("Browser initialization failed")
            
            # Verify browser is still connected
            if browser is None or not browser.is_connected():
                logging.warning("Browser disconnected, reinitializing...")
                reset_browser_resources("browser disconnected")
                context = get_browser()
                if context is None:
                    raise RuntimeError("Browser reinitialization failed")
            
            # Create a new page for this screenshot
            logging.info("Creating new page...")
            page = context.new_page()
            
            # Navigate to URL with longer timeout for Raspberry Pi
            logging.info(f"Navigating to {url}...")
            page.goto(url, timeout=120000, wait_until="networkidle")  # 2 minutes timeout
            
            # Take screenshot
            logging.info("Taking screenshot...")
            screenshot = page.screenshot(type='png', full_page=False)
            screenshot_io = BytesIO(screenshot)
            image = Image.open(screenshot_io).convert('L')
            image = image.resize((epd.width, epd.height))

            if full_refresh:
                epd.init()
                epd.Clear()
                epd.display(epd.getbuffer(image))
                epd.sleep()
            else:
                epd.init_part()
                epd.display_Partial(epd.getbuffer(image), 0, 0, epd.width, epd.height)
                epd.sleep()

            logging.info("Display updated with %s refresh", "full" if full_refresh else "partial")
            
            # Close page immediately after success to prevent FD leak
            if page is not None:
                try:
                    page.close()
                    page = None  # Mark as closed
                    logging.info("Page closed successfully")
                except Exception as e:
                    logging.warning("Error closing page after success: %s", e)
            
            break  # Success - exit retry loop

        except Exception as e:
            logging.error("Error capturing and displaying: %s", e)
            retry_count += 1
            logging.info("Retrying after error (attempt %d/%d)", retry_count, max_retries)
            
            # On error, close browser and restart
            reset_browser_resources("capture error")

        finally:
            # Close the page we created
            if page is not None:
                try:
                    page.close()
                except Exception as e:
                    logging.warning("Error closing page: %s", e)
            
            # Clean up image resources
            if image is not None:
                image.close()
            if screenshot_io is not None:
                screenshot_io.close()
            
        time.sleep(5)  # Wait before retry

    log_open_fds("capture_and_display - end")

@app.route('/updatescreen', methods=['GET'])
def update_screen():
    logging.info("Received request to update screen")
    with update_lock:
        if not display_initialized:
            logging.info("Reinitializing display as it was not initialized")
            initialize_epaper()
        capture_and_display(full_refresh=True)
        return "Screen updated successfully", 200

def main_loop():
    """Main loop that handles periodic screen updates."""
    global last_quick_update, last_full_update, display_initialized, cleared_screen
    logging.info("Entering main loop")
    log_open_fds("main_loop - start")
    try:
        while not shutdown_event.is_set():
            try:
                if check_website():
                    cleared_screen = False
                    current_time = time.time()
                    if update_lock.locked():
                        logging.debug("Update lock is active, sleeping for 0.5 seconds")
                        time.sleep(0.5)
                        continue
                    with update_lock:
                        if current_time - last_full_update >= full_update_interval:
                            capture_and_display(full_refresh=True)
                            last_full_update = current_time
                        elif current_time - last_quick_update >= quick_update_interval:
                            capture_and_display(full_refresh=False)
                            last_quick_update = current_time
                else:
                    logging.warning("Website is not accessible, waiting 10 seconds")
                    if not cleared_screen:
                        logging.info("Clearing screen as website is not accessible")
                        clear_screen()
                        cleared_screen = True
                    time.sleep(10)
            except Exception as e:
                logging.error("Unhandled exception in main loop: %s", e)
                time.sleep(5)
    except Exception as e:
        logging.error("Critical error in main loop: %s", e)
    finally:
        cleanup()
    log_open_fds("main_loop - end")

def start_flask_server():
    """Start the Flask server using Waitress in a separate daemon thread."""
    logging.info("Starting Flask server with Waitress")
    log_open_fds("start_flask_server - start")
    server = Thread(target=lambda: serve(app, host='0.0.0.0', port=5002), daemon=True)
    server.start()
    log_open_fds("start_flask_server - end")
    return server

if __name__ == "__main__":
    def signal_handler(sig, frame):
        logging.info("Received termination signal (Ctrl+C), shutting down...")
        shutdown_event.set()  # Signal all threads to stop
        
        # Quick cleanup without blocking
        try:
            # Close Playwright first (most important)
            stop_playwright_worker()
            reset_browser_resources("signal handler (fallback)")
            
            # Put display to sleep (skip epd.Clear() as it takes 4 seconds)
            try:
                epd.sleep()
                epd7in5_V2.epdconfig.module_exit()
            except:
                pass
            
            logging.info("Quick cleanup completed")
        except Exception as e:
            logging.error("Error during quick cleanup: %s", e)
        finally:
            # Force exit immediately
            os._exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    start_flask_server()

    cloudflare_thread = Thread(target=periodic_cloudflare_update, daemon=True)
    cloudflare_thread.start()

    main_loop()
