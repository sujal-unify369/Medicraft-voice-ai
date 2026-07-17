import base64
import io
import json
import time
from locust import User, task, between
import websocket

# A minimal, valid blank WebM container byte payload.
# Groq's media processor checks headers; this header makes it recognize it as a valid media stream.
MINIMAL_WEBM_BASE64 = (
    "GkXfo0AgQoaBAUL3gQFC8oEEQvOBCEKCQAR3ZWJtQoeBAkKFgQIYU4BnQI0VSalmQCgq17FAAw9"
    "CQE2AQAZ3aGFtbXlXQUAGd2hhbW15RIlACECPQAAAAAAAFlSua0AxrkAu14EBY8WBAZyBACK1nEA"
    "DdW5khkAFVl9WUDglhohAA1ZQOIOBAeBABrCBCLqBCB9DtnVAIueBAKNAHIEAAIAwAQCdASoIAAg"
    "AAUAmJaQAA3AA/vz0AAA="
)
DUMMY_AUDIO_CHUNK = base64.b64decode(MINIMAL_WEBM_BASE64)

class VoicePipelineUser(User):
    # Simulate a typical pause between turns (e.g., user speaking, waiting for reply)
    wait_time = between(2.0, 5.0)

    def on_start(self):
        """Executes when a simulated user connects to the server."""
        # Convert host string from http:// to ws://
        ws_url = self.environment.host.replace("http://", "ws://").replace("https://", "wss://")
        
        # Clean double slashes out if they exist
        target_url = f"{ws_url.rstrip('/')}/ws/upload-endpoint"
        
        # Set up a counter to track conversational conversational turns
        self.turn_counter = 0

        custom_headers = [
            "User-Agent: LocustLoadTester"
        ]

        # Pass specific origin validation configurations explicitly
        self.ws = websocket.create_connection(
            target_url,
            header=custom_headers,
            origin="http://127.0.0.1:8000"
        )

    def on_stop(self):
        """Gracefully disconnects when the test is ended."""
        if hasattr(self, 'ws') and self.ws:
            self.ws.close()

    @task
    def simulate_voice_turn(self):
        """Simulates a complete utterance loop: streaming audio followed by processing command."""
        self.turn_counter += 1
        current_turn = self.turn_counter
        
        start_time = time.time()
        try:
            # 1. Simulate live mic streaming: Send the valid WebM container chunks
            # We send 3 bursts to match how your accumulator gathers data
            for _ in range(3):
                self.ws.send_binary(DUMMY_AUDIO_CHUNK)
                time.sleep(0.2) # Short gap mimicking streaming chunks arriving over network

            # 2. Tell the backend to stop collecting audio data and begin processing STT->LLM->TTS
            control_payload = {
                "type": "stop_and_process",
                "turn_id": current_turn
            }
            self.ws.send(json.dumps(control_payload))

            # 3. Block and wait to intercept the text and structural payload returns from your pipeline
            while True:
                opcode, data = self.ws.recv_data()
                
                # If it's text data, evaluate if the AI processing chain finished
                if opcode == websocket.ABNF.OPCODE_TEXT:
                    parsed = json.loads(data.decode('utf-8'))
                    
                    # Log failure if the backend bubbles up processing exceptions
                    if parsed.get("type") == "error":
                        self.environment.events.request.fire(
                            request_type="WS_TURN",
                            name="Process Utterance",
                            response_time=(time.time() - start_time) * 1000,
                            response_length=len(data),
                            exception=Exception(f"Backend error: {parsed.get('text')}")
                        )
                        break
                    
                # Once the backend sends down the binary audio output frame (TTS Response), the loop finishes
                elif opcode == websocket.ABNF.OPCODE_BINARY:
                    # Fire a successful metrics marker in Locust charts
                    self.environment.events.request.fire(
                        request_type="WS_TURN",
                        name="Process Utterance",
                        response_time=(time.time() - start_time) * 1000,
                        response_length=len(data),
                        exception=None
                    )
                    break

        except Exception as e:
            self.environment.events.request.fire(
                request_type="WS_TURN",
                name="Process Utterance",
                response_time=(time.time() - start_time) * 1000,
                response_length=0,
                exception=e
            )
            # Force reconnection on connection dropping out underneath us
            self.on_start()