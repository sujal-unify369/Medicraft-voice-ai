from fastapi import FastAPI, Request,Response
from fastapi.middleware.cors import CORSMiddleware
from .routes import router


def create_app() -> FastAPI:
    app = FastAPI(
        title="Medicraft Voice AI API",
        description="Voice AI-enabled conversation and data extraction system",
        version="1.0.0",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True, #chankge in production
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # @app.post("/webhook")
    # async def handle_telnyx_webhook(request: Request):
    #     body_bytes = await request.body()
    #     body_str = body_bytes.decode("utf-8").strip()

    #     if not body_str:
    #         print("Webhook received an empty request body (likely a test ping).")
    #         return Response(content="Empty body received", status_code=200)

    #     try:
    #         payload = json.loads(body_str)
    #     except json.JSONDecodeError:
    #         print("Webhook received invalid JSON data.")
    #         return Response(content="Invalid JSON", status_code=400)

    #     event_type = payload.get("data", {}).get("event_type")
    #     print(f"Telnyx Event Received: {event_type}")
        
    #     if event_type == "call.initiated":
    #         call_control_id = payload["data"]["payload"]["call_control_id"]
            
    #         # 1. FIXED: Set your exact Cloudflare streaming URL
    #         CLOUDFLARE_WS_URL = "wss://://trycloudflare.com"
            
    #         # 2. FIXED: Corrected the full API endpoint path (://telnyx.com...)
    #         telnyx_api_url = f"https://://telnyx.com/{call_control_id}/actions/stream_start"
            
    #         headers = {
    #             "Authorization": f"Bearer {TELNYX_API_KEY}",
    #             "Content-Type": "application/json"
    #         }
            
    #         stream_payload = {
    #             "stream_url": CLOUDFLARE_WS_URL,
    #             "stream_track": "both_tracks",
    #             "format": "PCMU"
    #         }
            
    #         # If this endpoint is wrong, it returns a 405 from Telnyx's side
    #         response = requests.post(telnyx_api_url, json=stream_payload, headers=headers)
    #         print(f"Telnyx Stream Action Status: {response.status_code}")
    #         print(f"Telnyx Stream Action Response: {response.text}")

    #     return Response(status_code=200)

    #     return Response(status_code=200)

    app.include_router(router)

    return app