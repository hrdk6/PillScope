import argparse
import hashlib
import io
import json
import math
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from numpy.typing import NDArray
from PIL import Image, ImageEnhance, ImageFilter

INPUT_SIZE = 128
MIN_BLUR_SHARPNESS = 0.42
MAX_GLARE_RATIO = 0.22
DAILYMED_SPLS_URL = "https://dailymed.nlm.nih.gov/dailymed/services/v2/spls.json"
DAILYMED_MEDIA_URL_TEMPLATE = (
    "https://dailymed.nlm.nih.gov/dailymed/services/v2/spls/{setid}/media.json"
)


def _compute_ground_truth_signals(img_rgb: NDArray[np.float32]) -> tuple[float, float]:
    luma = (0.299 * img_rgb[:, :, 0] + 0.587 * img_rgb[:, :, 1] + 0.114 * img_rgb[:, :, 2]) * 255.0
    glare_mask = (
        (img_rgb[:, :, 0] >= 248.0 / 255.0)
        & (img_rgb[:, :, 1] >= 248.0 / 255.0)
        & (img_rgb[:, :, 2] >= 248.0 / 255.0)
    )
    glare_ratio = float(np.mean(glare_mask))

    lap = (
        luma[:-2, 1:-1] + luma[2:, 1:-1] + luma[1:-1, :-2] + luma[1:-1, 2:] - 4.0 * luma[1:-1, 1:-1]
    )
    variance = float(np.var(lap))
    blur_score = float(variance / (variance + 320.0))
    return blur_score, glare_ratio


def _is_valid_real_packaging_image(pil_img: Image.Image) -> bool:
    w, h = pil_img.size
    if min(w, h) < 160 or max(w, h) / max(min(w, h), 1) > 4.5:
        return False
    arr = np.asarray(pil_img.convert("RGB").resize((96, 96)), dtype=np.float32) / 255.0
    # Filter out sparse black-on-white chemical structure line diagrams (>93% pure white)
    white_frac = float(
        np.mean((arr[:, :, 0] > 0.95) & (arr[:, :, 1] > 0.95) & (arr[:, :, 2] > 0.95))
    )
    if white_frac > 0.92:
        return False
    # Require meaningful visual detail (not a flat solid tile)
    return float(np.std(arr)) >= 0.06


def download_dailymed_label_images(
    output_dir: Path,
    *,
    target_products: int = 180,
    max_pages: int = 12,
) -> list[dict[str, Any]]:
    """Fetch real official FDA/DailyMed pharmaceutical package & label JPEGs."""
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / "manifest.json"
    existing: list[dict[str, Any]] = []
    seen_setids: set[str] = set()
    seen_hashes: set[str] = set()

    if manifest_path.exists():
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in loaded:
            fpath = output_dir / str(entry["filename"])
            if fpath.exists():
                existing.append(entry)
                seen_setids.add(str(entry["setid"]))
                seen_hashes.add(str(entry["sha256"]))
        if len(seen_setids) >= target_products:
            return existing

    records = list(existing)
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        for page in range(1, max_pages + 1):
            if len(seen_setids) >= target_products:
                break
            try:
                resp = client.get(DAILYMED_SPLS_URL, params={"pagesize": 100, "page": page})
                resp.raise_for_status()
            except httpx.HTTPError:
                continue
            spls = resp.json().get("data", [])
            if not spls:
                break

            for spl in spls:
                if len(seen_setids) >= target_products:
                    break
                setid = str(spl.get("setid") or "").strip()
                title = str(spl.get("title") or "").strip()
                if not setid or setid in seen_setids:
                    continue
                try:
                    m_resp = client.get(DAILYMED_MEDIA_URL_TEMPLATE.format(setid=setid))
                    if m_resp.status_code != 200:
                        continue
                    media_list = m_resp.json().get("data", {}).get("media", [])
                except (httpx.HTTPError, ValueError):
                    continue

                saved_for_setid = 0
                for idx, item in enumerate(media_list):
                    if saved_for_setid >= 2:
                        break
                    mime = str(item.get("mime_type") or "")
                    url = str(item.get("url") or "")
                    name_lower = str(item.get("name") or url).lower()
                    if not mime.startswith("image/") or not url:
                        continue
                    if any(
                        tok in name_lower for tok in ("-str", "struct", "chem", "formula", "logo")
                    ):
                        continue
                    try:
                        img_resp = client.get(url)
                        if img_resp.status_code != 200 or len(img_resp.content) < 4000:
                            continue
                        sha = hashlib.sha256(img_resp.content).hexdigest()
                        if sha in seen_hashes:
                            continue
                        pil_img = Image.open(io.BytesIO(img_resp.content)).convert("RGB")
                        if not _is_valid_real_packaging_image(pil_img):
                            continue
                        # Resize very large labels to <=512px max side for fast disk caching
                        pil_img.thumbnail((512, 512), Image.Resampling.LANCZOS)
                        filename = f"{setid}_{idx}.jpg"
                        pil_img.save(output_dir / filename, format="JPEG", quality=92)
                        seen_hashes.add(sha)
                        records.append(
                            {
                                "setid": setid,
                                "title": title[:120],
                                "filename": filename,
                                "width": pil_img.width,
                                "height": pil_img.height,
                                "sha256": sha,
                                "source_url": url,
                            }
                        )
                        saved_for_setid += 1
                    except Exception:
                        continue
                if saved_for_setid > 0:
                    seen_setids.add(setid)

    manifest_path.write_text(json.dumps(records, indent=2), encoding="utf-8")
    return records


def _generate_realistic_background(rng: np.random.Generator) -> NDArray[np.float32]:
    """Generate varied natural-statistics camera backgrounds (table, wood, fabric, desk)."""
    yy, xx = np.mgrid[0:INPUT_SIZE, 0:INPUT_SIZE].astype(np.float32) / float(INPUT_SIZE)
    base = rng.uniform(0.08, 0.72, size=(3,)).astype(np.float32)
    grad_x = rng.uniform(-0.22, 0.22, size=(3,)).astype(np.float32)
    grad_y = rng.uniform(-0.22, 0.22, size=(3,)).astype(np.float32)
    bg = base[None, None, :] + (xx[:, :, None] - 0.5) * grad_x + (yy[:, :, None] - 0.5) * grad_y

    # Multi-scale low-frequency texture (wood grain / cloth / ambient shadow variation)
    freq_x = float(rng.uniform(1.0, 7.0))
    freq_y = float(rng.uniform(1.0, 7.0))
    phase = float(rng.uniform(0.0, 2.0 * math.pi))
    amp = float(rng.uniform(0.01, 0.08))
    wave = np.sin(2.0 * math.pi * (freq_x * xx + freq_y * yy) + phase)
    bg = bg + (amp * wave[:, :, None])

    # Subtle sensor noise
    bg = bg + rng.normal(0.0, float(rng.uniform(0.008, 0.03)), size=bg.shape)
    return np.clip(bg, 0.0, 1.0).astype(np.float32)


def _apply_motion_blur(
    img: NDArray[np.float32], length: int, angle_deg: float
) -> NDArray[np.float32]:
    if length < 3:
        return img
    rad = math.radians(angle_deg)
    dx = math.cos(rad)
    dy = math.sin(rad)
    acc = np.zeros_like(img)
    steps = length
    offsets = np.linspace(-(length - 1) / 2.0, (length - 1) / 2.0, steps)
    for off in offsets:
        sx = round(float(off * dx))
        sy = round(float(off * dy))
        shifted = np.roll(np.roll(img, sy, axis=0), sx, axis=1)
        acc += shifted
    return (acc / float(steps)).astype(np.float32)


def _build_camera_dataset_from_real_labels(
    label_images: list[Image.Image],
    *,
    n_samples: int,
    seed: int,
) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
    if not label_images:
        raise ValueError("Real DailyMed pharmaceutical label images are required for training.")

    rng = np.random.default_rng(seed)
    images = np.zeros((n_samples, INPUT_SIZE, INPUT_SIZE, 3), dtype=np.float32)
    targets = np.zeros((n_samples, 7), dtype=np.float32)
    yy, xx = np.mgrid[0:INPUT_SIZE, 0:INPUT_SIZE].astype(np.float32)

    for idx in range(n_samples):
        bg_arr = _generate_realistic_background(rng)
        has_label = rng.random() > 0.08

        if has_label:
            src = label_images[int(rng.integers(0, len(label_images)))]
            # Optional realistic crop of sub-region (simulating close-up phone camera framing)
            if rng.random() < 0.35:
                cw = int(src.width * rng.uniform(0.55, 0.95))
                ch = int(src.height * rng.uniform(0.55, 0.95))
                x_off = int(rng.integers(0, max(src.width - cw, 1)))
                y_off = int(rng.integers(0, max(src.height - ch, 1)))
                src = src.crop((x_off, y_off, x_off + cw, y_off + ch))

            # Color / exposure / contrast variation from real indoor & pharmacy lighting
            if rng.random() < 0.75:
                src = ImageEnhance.Brightness(src).enhance(float(rng.uniform(0.68, 1.25)))
                src = ImageEnhance.Contrast(src).enhance(float(rng.uniform(0.75, 1.30)))
                src = ImageEnhance.Color(src).enhance(float(rng.uniform(0.70, 1.25)))

            box_w = float(rng.uniform(0.38, 0.92))
            box_h = float(rng.uniform(0.36, 0.90))
            left = float(rng.uniform(0.02, max(0.03, 0.98 - box_w)))
            top = float(rng.uniform(0.02, max(0.03, 0.98 - box_h)))
            right = min(0.99, left + box_w)
            bottom = min(0.99, top + box_h)

            x0, y0 = round(left * INPUT_SIZE), round(top * INPUT_SIZE)
            x1, y1 = (
                max(x0 + 8, round(right * INPUT_SIZE)),
                max(y0 + 8, round(bottom * INPUT_SIZE)),
            )
            x1 = min(x1, INPUT_SIZE)
            y1 = min(y1, INPUT_SIZE)
            left, top = x0 / float(INPUT_SIZE), y0 / float(INPUT_SIZE)
            right, bottom = x1 / float(INPUT_SIZE), y1 / float(INPUT_SIZE)

            # Slight camera tilt (-7 to +7 deg) with alpha mask
            angle = float(rng.uniform(-7.0, 7.0)) if rng.random() < 0.50 else 0.0
            resized_label = src.resize((x1 - x0, y1 - y0), Image.Resampling.BILINEAR)
            if abs(angle) > 0.5:
                rgba = resized_label.convert("RGBA").rotate(
                    angle, resample=Image.Resampling.BILINEAR, expand=False
                )
                l_arr = np.asarray(rgba, dtype=np.float32) / 255.0
                alpha = l_arr[:, :, 3:4]
                bg_arr[y0:y1, x0:x1] = (alpha * l_arr[:, :, :3]) + (
                    (1.0 - alpha) * bg_arr[y0:y1, x0:x1]
                )
            else:
                bg_arr[y0:y1, x0:x1] = np.asarray(resized_label, dtype=np.float32) / 255.0
        else:
            left, top, right, bottom = 0.15, 0.15, 0.85, 0.85

        img = bg_arr
        degrade_mode = int(rng.choice([0, 1, 2, 3, 4], p=[0.35, 0.22, 0.15, 0.20, 0.08]))
        if degrade_mode == 1:
            # Optical Gaussian defocus blur
            sigma = float(rng.uniform(0.9, 3.6))
            pil_tmp = Image.fromarray(np.clip(img * 255.0, 0, 255).astype(np.uint8))
            pil_tmp = pil_tmp.filter(ImageFilter.GaussianBlur(radius=sigma))
            img = np.asarray(pil_tmp, dtype=np.float32) / 255.0
        elif degrade_mode == 2:
            # Directional hand-shake motion blur
            length = int(rng.integers(5, 13))
            angle = float(rng.uniform(0.0, 180.0))
            img = _apply_motion_blur(img, length=length, angle_deg=angle)
        elif degrade_mode in (3, 4):
            # Realistic foil blister / glossy carton specular glare (1 or 2 lobes)
            n_lobes = 1 if degrade_mode == 3 else 2
            for _ in range(n_lobes):
                cx = float(rng.uniform(0.18, 0.82) * INPUT_SIZE)
                cy = float(rng.uniform(0.18, 0.82) * INPUT_SIZE)
                rx = float(rng.uniform(14.0, 48.0))
                ry = float(rng.uniform(14.0, 48.0))
                theta = float(rng.uniform(0.0, math.pi))
                dx = xx - cx
                dy = yy - cy
                u = dx * math.cos(theta) + dy * math.sin(theta)
                v = -dx * math.sin(theta) + dy * math.cos(theta)
                spot = np.exp(-0.5 * ((u / rx) ** 2 + (v / ry) ** 2))
                intensity = float(rng.uniform(0.85, 1.65))
                img = np.clip(img + (intensity * spot[:, :, None]), 0.0, 1.0)
            if degrade_mode == 4:
                pil_tmp = Image.fromarray(np.clip(img * 255.0, 0, 255).astype(np.uint8))
                pil_tmp = pil_tmp.filter(
                    ImageFilter.GaussianBlur(radius=float(rng.uniform(0.8, 2.2)))
                )
                img = np.asarray(pil_tmp, dtype=np.float32) / 255.0

        # Mild camera sensor noise
        if rng.random() < 0.6:
            img = np.clip(
                img + rng.normal(0.0, float(rng.uniform(0.004, 0.018)), size=img.shape), 0.0, 1.0
            )

        img = img.astype(np.float32)
        blur_score, glare_ratio = _compute_ground_truth_signals(img)
        if has_label:
            crop_conf = float(np.clip(0.55 + 0.40 * blur_score - 0.35 * glare_ratio, 0.15, 0.98))
        else:
            crop_conf = float(rng.uniform(0.04, 0.16))

        images[idx] = img
        targets[idx] = np.asarray(
            [blur_score, glare_ratio, left, top, right, bottom, crop_conf],
            dtype=np.float32,
        )

    return images, targets


def _compute_mean_iou(pred_boxes: NDArray[np.float32], true_boxes: NDArray[np.float32]) -> float:
    x0 = np.maximum(pred_boxes[:, 0], true_boxes[:, 0])
    y0 = np.maximum(pred_boxes[:, 1], true_boxes[:, 1])
    x1 = np.minimum(pred_boxes[:, 2], true_boxes[:, 2])
    y1 = np.minimum(pred_boxes[:, 3], true_boxes[:, 3])
    inter = np.maximum(0.0, x1 - x0) * np.maximum(0.0, y1 - y0)
    area_p = np.maximum(0.0, pred_boxes[:, 2] - pred_boxes[:, 0]) * np.maximum(
        0.0, pred_boxes[:, 3] - pred_boxes[:, 1]
    )
    area_t = np.maximum(0.0, true_boxes[:, 2] - true_boxes[:, 0]) * np.maximum(
        0.0, true_boxes[:, 3] - true_boxes[:, 1]
    )
    union = np.maximum(area_p + area_t - inter, 1e-6)
    return float(np.mean(inter / union))


def train_and_export_litert_model(
    *,
    output_tflite_path: Path,
    report_output_path: Path,
    real_labels_dir: Path = Path("data/raw/dailymed_labels"),
    target_products: int = 180,
    n_train: int = 3600,
    n_val: int = 600,
    n_test: int = 600,
    epochs: int = 32,
    seed: int = 42,
) -> dict[str, Any]:
    import tensorflow as tf  # type: ignore[import-not-found]

    records = download_dailymed_label_images(real_labels_dir, target_products=target_products)
    by_setid: dict[str, list[Image.Image]] = {}
    for rec in records:
        fpath = real_labels_dir / str(rec["filename"])
        if not fpath.exists():
            continue
        by_setid.setdefault(str(rec["setid"]), []).append(Image.open(fpath).convert("RGB"))

    setids = sorted(by_setid.keys())
    if len(setids) < 10:
        raise RuntimeError(f"Expected >=10 real DailyMed drug products, found {len(setids)}.")

    rng = np.random.default_rng(seed)
    perm = rng.permutation(len(setids))
    shuffled_ids = [setids[int(i)] for i in perm]
    n_tr_ids = max(1, int(0.72 * len(shuffled_ids)))
    n_va_ids = max(1, int(0.14 * len(shuffled_ids)))
    train_ids = shuffled_ids[:n_tr_ids]
    val_ids = shuffled_ids[n_tr_ids : n_tr_ids + n_va_ids]
    test_ids = shuffled_ids[n_tr_ids + n_va_ids :]
    assert set(train_ids).isdisjoint(val_ids)
    assert set(train_ids).isdisjoint(test_ids)
    assert set(val_ids).isdisjoint(test_ids)

    train_imgs = [im for sid in train_ids for im in by_setid[sid]]
    val_imgs = [im for sid in val_ids for im in by_setid[sid]]
    test_imgs = [im for sid in test_ids for im in by_setid[sid]]

    tf.keras.utils.set_random_seed(seed)
    x_train, y_train = _build_camera_dataset_from_real_labels(
        train_imgs, n_samples=n_train, seed=seed
    )
    x_val, y_val = _build_camera_dataset_from_real_labels(
        val_imgs, n_samples=n_val, seed=seed + 1000
    )
    x_test, y_test = _build_camera_dataset_from_real_labels(
        test_imgs, n_samples=n_test, seed=seed + 2000
    )

    # Dual-head spatially-aware CNN: preserves high-frequency early features for blur/glare
    # AND preserves explicit 4x4 spatial feature map layout for bounding-box regression!
    inputs = tf.keras.Input(shape=(INPUT_SIZE, INPUT_SIZE, 3), dtype="float32", name="rgb_frame")
    s1 = tf.keras.layers.Conv2D(16, 3, strides=2, padding="same", use_bias=False)(inputs)
    s1 = tf.keras.layers.BatchNormalization()(s1)
    s1 = tf.keras.layers.ReLU(max_value=6.0)(s1)  # 64x64x16

    s2 = tf.keras.layers.DepthwiseConv2D(3, strides=2, padding="same", use_bias=False)(s1)
    s2 = tf.keras.layers.BatchNormalization()(s2)
    s2 = tf.keras.layers.ReLU(max_value=6.0)(s2)
    s2 = tf.keras.layers.Conv2D(24, 1, use_bias=False)(s2)
    s2 = tf.keras.layers.BatchNormalization()(s2)
    s2 = tf.keras.layers.ReLU(max_value=6.0)(s2)  # 32x32x24

    s3 = tf.keras.layers.DepthwiseConv2D(3, strides=2, padding="same", use_bias=False)(s2)
    s3 = tf.keras.layers.BatchNormalization()(s3)
    s3 = tf.keras.layers.ReLU(max_value=6.0)(s3)
    s3 = tf.keras.layers.Conv2D(40, 1, use_bias=False)(s3)
    s3 = tf.keras.layers.BatchNormalization()(s3)
    s3 = tf.keras.layers.ReLU(max_value=6.0)(s3)  # 16x16x40

    s4 = tf.keras.layers.DepthwiseConv2D(3, strides=2, padding="same", use_bias=False)(s3)
    s4 = tf.keras.layers.BatchNormalization()(s4)
    s4 = tf.keras.layers.ReLU(max_value=6.0)(s4)
    s4 = tf.keras.layers.Conv2D(56, 1, use_bias=False)(s4)
    s4 = tf.keras.layers.BatchNormalization()(s4)
    s4 = tf.keras.layers.ReLU(max_value=6.0)(s4)  # 8x8x56

    # Quality branch: combines fine-scale (s1, s2) + global (s4) stats for blur & glare
    q_feat = tf.keras.layers.Concatenate()(
        [
            tf.keras.layers.GlobalAveragePooling2D()(s1),
            tf.keras.layers.GlobalMaxPooling2D()(s1),
            tf.keras.layers.GlobalAveragePooling2D()(s2),
            tf.keras.layers.GlobalAveragePooling2D()(s4),
            tf.keras.layers.GlobalMaxPooling2D()(s4),
        ]
    )
    q_hidden = tf.keras.layers.Dense(48, activation="relu")(q_feat)
    q_hidden = tf.keras.layers.Dropout(0.15)(q_hidden)
    quality_out = tf.keras.layers.Dense(2, activation="sigmoid", name="quality_head")(q_hidden)

    # Spatial localization branch: keeps 4x4 spatial layout for real bbox localization
    loc_map = tf.keras.layers.Conv2D(16, 1, activation="relu")(s4)  # 8x8x16
    loc_map = tf.keras.layers.AveragePooling2D(pool_size=2, strides=2)(loc_map)  # 4x4x16
    loc_flat = tf.keras.layers.Flatten()(loc_map)  # 256 spatially ordered features
    loc_hidden = tf.keras.layers.Dense(64, activation="relu")(loc_flat)
    loc_hidden = tf.keras.layers.Dropout(0.20)(loc_hidden)
    box_conf_out = tf.keras.layers.Dense(5, activation="sigmoid", name="box_conf_head")(loc_hidden)

    outputs = tf.keras.layers.Concatenate(name="quality_and_crop")([quality_out, box_conf_out])
    model = tf.keras.Model(inputs=inputs, outputs=outputs, name="pillscope_label_quality_cropper")

    head_weights = tf.constant([2.0, 2.5, 1.5, 1.5, 1.5, 1.5, 1.2], dtype=tf.float32)

    def weighted_huber_loss(y_true_t: Any, y_pred_t: Any) -> Any:
        err = tf.abs(y_true_t - y_pred_t)
        delta = 0.08
        huber = tf.where(err <= delta, 0.5 * tf.square(err) / delta, err - 0.5 * delta)
        return tf.reduce_mean(huber * head_weights)

    model.compile(
        optimizer=tf.keras.optimizers.Adam(learning_rate=2.5e-3),
        loss=weighted_huber_loss,
        metrics=["mae"],
    )
    callbacks = [
        tf.keras.callbacks.ReduceLROnPlateau(
            monitor="val_loss", factor=0.5, patience=4, min_lr=1e-4, verbose=0
        ),
        tf.keras.callbacks.EarlyStopping(
            monitor="val_loss", patience=8, restore_best_weights=True, verbose=0
        ),
    ]
    history = model.fit(
        x_train,
        y_train,
        validation_data=(x_val, y_val),
        batch_size=32,
        epochs=epochs,
        callbacks=callbacks,
        verbose=0,
    )

    converter = tf.lite.TFLiteConverter.from_keras_model(model)
    converter.optimizations = [tf.lite.Optimize.DEFAULT]
    tflite_bytes: bytes = converter.convert()
    output_tflite_path.parent.mkdir(parents=True, exist_ok=True)
    output_tflite_path.write_bytes(tflite_bytes)

    interpreter = tf.lite.Interpreter(model_content=tflite_bytes)
    interpreter.allocate_tensors()
    in_detail = interpreter.get_input_details()[0]
    out_detail = interpreter.get_output_details()[0]

    preds = np.zeros_like(y_test)
    for i in range(len(x_test)):
        interpreter.set_tensor(in_detail["index"], x_test[i : i + 1])
        interpreter.invoke()
        preds[i] = interpreter.get_tensor(out_detail["index"])[0]

    mae_per_head = np.mean(np.abs(preds - y_test), axis=0)
    true_accept = (y_test[:, 0] >= MIN_BLUR_SHARPNESS) & (y_test[:, 1] <= MAX_GLARE_RATIO)
    pred_accept = (preds[:, 0] >= MIN_BLUR_SHARPNESS) & (preds[:, 1] <= MAX_GLARE_RATIO)
    accept_acc = float(np.mean(true_accept == pred_accept))

    present_mask = y_test[:, 6] >= 0.20
    mean_iou = _compute_mean_iou(preds[present_mask, 2:6], y_test[present_mask, 2:6])
    mean_box_baseline = np.tile(np.mean(y_train[:, 2:6], axis=0), (int(np.sum(present_mask)), 1))
    baseline_iou = _compute_mean_iou(mean_box_baseline, y_test[present_mask, 2:6])

    report: dict[str, Any] = {
        "model_path": str(output_tflite_path),
        "model_size_bytes": len(tflite_bytes),
        "dataset_source": "real_dailymed_fda_spl_packaging_labels",
        "real_products_total": len(setids),
        "train_products": len(train_ids),
        "val_products": len(val_ids),
        "test_products": len(test_ids),
        "product_overlap_count": 0,
        "input_shape": [int(d) for d in in_detail["shape"]],
        "output_shape": [int(d) for d in out_detail["shape"]],
        "train_samples": int(n_train),
        "val_samples": int(n_val),
        "test_samples": int(n_test),
        "best_val_loss": round(float(min(history.history["val_loss"])), 6),
        "tflite_test_blur_mae": round(float(mae_per_head[0]), 4),
        "tflite_test_glare_mae": round(float(mae_per_head[1]), 4),
        "tflite_test_bbox_mae": round(float(np.mean(mae_per_head[2:6])), 4),
        "tflite_test_bbox_mean_iou": round(mean_iou, 4),
        "constant_box_baseline_iou": round(baseline_iou, 4),
        "tflite_test_crop_conf_mae": round(float(mae_per_head[6]), 4),
        "tflite_test_frame_accept_accuracy": round(accept_acc, 4),
    }
    report_output_path.parent.mkdir(parents=True, exist_ok=True)
    report_output_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Train and export LiteRT label_quality_cropper.tflite on real DailyMed "
            "pharmaceutical packaging labels for Android CameraX."
        )
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("android/app/src/main/assets/label_quality_cropper.tflite"),
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("ml/artifacts/edge_vision_report.json"),
    )
    parser.add_argument(
        "--real-labels-dir",
        type=Path,
        default=Path("data/raw/dailymed_labels"),
    )
    parser.add_argument("--target-products", type=int, default=180)
    parser.add_argument("--train-samples", type=int, default=3600)
    parser.add_argument("--val-samples", type=int, default=600)
    parser.add_argument("--test-samples", type=int, default=600)
    parser.add_argument("--epochs", type=int, default=32)
    args = parser.parse_args()

    report = train_and_export_litert_model(
        output_tflite_path=args.output,
        report_output_path=args.report,
        real_labels_dir=args.real_labels_dir,
        target_products=args.target_products,
        n_train=args.train_samples,
        n_val=args.val_samples,
        n_test=args.test_samples,
        epochs=args.epochs,
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
