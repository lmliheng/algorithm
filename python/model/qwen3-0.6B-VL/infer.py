# -*- coding: utf-8 -*-
"""
加载 projector.pt 做多模态推理 + 在验证集上评测（含换图消融检验）。
不改动 qwen3-VL.py，模型代码从它导入。

单图推理：
    python infer.py --image images/cat_000.jpg --question "图片中是什么动物？"
验证集评测（正确图准确率 + 换图消融准确率）：
    python infer.py --eval                 # 默认 val.jsonl 全量
    python infer.py --eval --limit 12      # 先测 12 条
    python train_save.py --epochs 3                 # 重新训练并覆盖 projector.pt
"""
import argparse
import importlib.util
import json
import random
import time
from pathlib import Path

import torch
from PIL import Image
from transformers import CLIPImageProcessor

HERE = Path(__file__).resolve().parent


def clip_source():
    """优先用本地 ./clip-vit-large-patch14（有 config.json 时），否则回退 HF 仓库名。"""
    local = HERE / "clip-vit-large-patch14"
    if (local / "config.json").is_file():
        return str(local)
    return "openai/clip-vit-large-patch14"


def load_vl_module():
    spec = importlib.util.spec_from_file_location("qwen3_vl", HERE / "qwen3-VL.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_model(mod, device, projector_path):
    ckpt_dir = str(HERE / "Qwen3-0.6B-Base")
    clip_name = clip_source()
    tokenizer, eos_token_id = mod.load_tokenizer(ckpt_dir)
    image_processor = CLIPImageProcessor.from_pretrained(clip_name)
    llm = mod.load_qwen3(ckpt_dir, device=device, dtype=torch.float32)
    vision_encoder = mod.VisionEncoder(model_name=clip_name, freeze=True).to(device)
    vision_projector = mod.VisionProjector(
        vision_hidden_size=vision_encoder.hidden_size,
        llm_hidden_size=llm.config.hidden_size,
    ).to(device)
    state = torch.load(projector_path, map_location=device, weights_only=True)
    vision_projector.load_state_dict(state)  # strict=True，键/形状对不上会直接报错
    model = mod.Qwen3VL(
        llm=llm,
        vision_encoder=vision_encoder,
        vision_projector=vision_projector,
    ).to(device)
    model.eval()
    return model, tokenizer, eos_token_id, image_processor


def make_inputs(tokenizer, image_processor, image, question, device):
    prompt = f"用户：{question}\n助手："  # 必须与 ImageTextDataset 里的 prompt 构造完全一致
    input_ids = torch.tensor(
        [tokenizer.encode(prompt, add_special_tokens=True).ids],
        dtype=torch.long,
        device=device,
    )
    pixel_values = image_processor(images=image, return_tensors="pt")["pixel_values"].to(device)
    return pixel_values, input_ids


def generate_answer(mod, model, tokenizer, eos_token_id, pixel_values, input_ids, args):
    result = model.generate(
        pixel_values,
        input_ids,
        max_new_tokens=args.max_new_tokens,
        temperature=args.temperature,
        top_k=args.top_k,
        eos_token_id=eos_token_id,
        return_metadata=True,  # 必须 True，decode_generation_batch 需要元数据 dict
    )
    return mod.decode_generation_batch(tokenizer, result)[0]


def open_rgb(path):
    with Image.open(path) as image:
        return image.convert("RGB")


def main():
    parser = argparse.ArgumentParser(description="多模态推理 / 验证集评测")
    parser.add_argument("--projector", default=str(HERE / "projector.pt"))
    parser.add_argument("--image", default=None, help="单图推理的图片路径")
    parser.add_argument("--question", default="图片中是什么动物？")
    parser.add_argument("--eval", action="store_true", help="在验证集上评测（含换图消融）")
    parser.add_argument("--val-jsonl", default=str(HERE / "val.jsonl"))
    parser.add_argument("--image-root", default=str(HERE / "images"))
    parser.add_argument("--max-new-tokens", type=int, default=16)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--top-k", type=int, default=None)
    parser.add_argument("--limit", type=int, default=0, help="只评测前 N 条（0 = 全量）")
    parser.add_argument("--seed", type=int, default=0, help="换图消融的随机种子")
    args = parser.parse_args()

    if not args.eval and not args.image:
        parser.error("请指定 --image 做单图推理，或 --eval 做验证集评测")
    if not Path(args.projector).is_file():
        raise SystemExit(
            f"找不到 {args.projector}：先运行 python train_save.py 训练并保存 projector.pt"
        )

    mod = load_vl_module()
    device = mod.pick_device()
    model, tokenizer, eos_token_id, image_processor = build_model(mod, device, args.projector)

    # ---------- 单图推理 ----------
    if args.image:
        image = open_rgb(args.image)
        pixel_values, input_ids = make_inputs(tokenizer, image_processor, image, args.question, device)
        answer = generate_answer(mod, model, tokenizer, eos_token_id, pixel_values, input_ids, args)
        print(f"问题：{args.question}")
        print(f"回答：{answer}")

    if not args.eval:
        return

    # ---------- 验证集评测 ----------
    rows = [json.loads(line) for line in open(args.val_jsonl, encoding="utf-8") if line.strip()]
    if args.limit > 0:
        rows = rows[: args.limit]
    if not rows:
        raise SystemExit("验证集为空")

    print(f"验证集样本数: {len(rows)}")
    pixel_list, id_list = [], []
    for row in rows:
        image = open_rgb(Path(args.image_root) / row["image"])
        pixel_values, input_ids = make_inputs(tokenizer, image_processor, image, row["question"], device)
        pixel_list.append(pixel_values)
        id_list.append(input_ids)

    def run_all(px_list):
        outputs = []
        for px, ids in zip(px_list, id_list):
            outputs.append(generate_answer(mod, model, tokenizer, eos_token_id, px, ids, args))
        return outputs

    def accuracy(outputs):
        ok = sum(1 for out, row in zip(outputs, rows) if out.strip() == row["answer"].strip())
        return ok / len(rows), ok

    t0 = time.time()
    outputs_ok = run_all(pixel_list)
    acc_ok, n_ok = accuracy(outputs_ok)
    print(f"[正确图片] 准确率 = {acc_ok * 100:.1f}% ({n_ok}/{len(rows)})，用时 {time.time() - t0:.0f}s")
    for i in range(min(3, len(rows))):
        print(f"  示例 {rows[i]['image']}: 正确={rows[i]['answer']!r}  输出={outputs_ok[i]!r}")

    # 换图消融：把图片随机打乱配给别的问题（问题文本不变）
    perm = list(range(len(rows)))
    random.Random(args.seed).shuffle(perm)
    pixel_shuffled = [pixel_list[p] for p in perm]
    outputs_shuf = run_all(pixel_shuffled)
    acc_shuf, n_shuf = accuracy(outputs_shuf)
    print(f"[换图消融] 准确率 = {acc_shuf * 100:.1f}% ({n_shuf}/{len(rows)})")
    print(f"看图依赖度（正确 - 换图）= {(acc_ok - acc_shuf) * 100:.1f} 个百分点")
    print("判读：前者高、后者掉到 ~随机水平（6 类约 16.7%）→ 模型真的在利用图像；"
          "两者接近 → 模型没怎么看图。")


if __name__ == "__main__":
    main()
