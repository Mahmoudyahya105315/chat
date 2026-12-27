import os
import time
import gradio as gr
from fastapi.responses import FileResponse

from server import HTML_PATH, app as chat_app

try:
    import spaces

    @spaces.GPU
    def _hf_zero_gpu_stub(x: str = "ok") -> str:
        return x
except Exception:
    def _hf_zero_gpu_stub(x: str = "ok") -> str:
        return x


with gr.Blocks(title="TmlyChat") as demo:
    gr.HTML(
        """
        <div style="text-align:center; padding:30px; font-family:Tahoma,sans-serif; direction:rtl;">
          <h2>💬 TmlyChat — مراسلة فورية عربية فائقة التوفير</h2>
          <p>اضغط الزر التالي لفتح تطبيق المراسلة بملء الشاشة:</p>
          <a href="/chat" target="_blank" style="display:inline-block; margin-top:12px; padding:14px 28px; background:#00a884; color:#06211b; font-weight:bold; border-radius:10px; text-decoration:none; font-size:16px;">
            🚀 فتح تطبيق المراسلة الآن
          </a>
        </div>
        """
    )
    btn = gr.Button("Ping", visible=False)
    out = gr.Textbox(visible=False)
    btn.click(_hf_zero_gpu_stub, inputs=[out], outputs=[out])


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "7860"))
    demo.launch(server_name="0.0.0.0", server_port=port, prevent_thread_lock=True)

    # Insert our FastAPI + WebSocket routes at index 0 BEFORE Gradio's catch-all SPA route
    gradio_app = demo.app
    custom_routes = []
    for route in chat_app.routes:
        path = getattr(route, "path", "")
        if path == "/" or path.startswith("/api/") or path.startswith("/ws/"):
            if path == "/":
                # Serve index.html on /chat so Gradio keeps /
                from starlette.routing import Route
                custom_routes.append(Route("/chat", lambda req: FileResponse(HTML_PATH), methods=["GET"]))
            else:
                custom_routes.append(route)

    gradio_app.router.routes[:0] = custom_routes

    while True:
        time.sleep(3600)
