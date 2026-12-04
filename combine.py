"""Merge a trio of sketches into one drawing with an OpenAI image model."""

from typing import Any

from .llms import openai_client


class Combine:
    @classmethod
    def openai_s3(cls, model_id: str, images: list[bytes], prompt: str) -> str:
        """Combine raw PNG bytes (e.g. pulled from S3) into one image; returns
        it base64-encoded. Takes bytes rather than disk paths, so the sketch
        pipeline never needs the trio on local disk. The OpenAI SDK accepts
        ``(filename, bytes, content_type)`` tuples anywhere it accepts a file
        handle."""
        files: list[Any] = [
            (f"image_{i}.png", body, "image/png") for i, body in enumerate(images)
        ]
        resp = openai_client().images.edit(
            model=model_id,
            image=files if len(files) > 1 else files[0],
            prompt=prompt,
            size="1024x1024",
            quality="medium",
        )
        if not resp.data or resp.data[0].b64_json is None:
            raise RuntimeError("OpenAI returned no image")
        return resp.data[0].b64_json
