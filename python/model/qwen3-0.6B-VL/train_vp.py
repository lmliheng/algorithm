# -*- coding: utf-8 -*-
"""
训练对齐层 VisionProjector（CLIP 与 Qwen3 冻结）并把学到的权重保存到 projector.pt。
不改动 qwen3-VL.py，模型/数据代码全部从它导入；训练循环在本文件内自带一份
（不依赖 qwen3-VL.py 的 train_one_epoch）。

用法：
    python train_save.py                    # 1 epoch，batch 4，保存到脚本目录 projector.pt
    python train_save.py --epochs 3
    python train_save.py --out projector_ep3.pt
"""
import argparse
import importlib.util
import time
from functools import partial
from pathlib import Path

import torch
from torch.utils.data import DataLoader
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


def main():
    parser = argparse.ArgumentParser(description="训练 VisionProjector 并保存 projector.pt")
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--lr", type=float, default=2e-5)
    parser.add_argument("--max-length", type=int, default=512)
    parser.add_argument("--train-jsonl", default=str(HERE / "train.jsonl"))
    parser.add_argument("--image-root", default=str(HERE / "images"))
    parser.add_argument("--out", default=str(HERE / "projector.pt"))
    args = parser.parse_args()

    mod = load_vl_module()
    device = mod.pick_device()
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
    model = mod.Qwen3VL(
        llm=llm,
        vision_encoder=vision_encoder,
        vision_projector=vision_projector,
    ).to(device)

    llm.requires_grad_(False)  # 冻结 LLM，只训练 projector

    trainable = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(trainable, lr=args.lr, weight_decay=0.01)

    dataset = mod.ImageTextDataset(
        jsonl_path=args.train_jsonl,
        tokenizer=tokenizer,
        image_processor=image_processor,
        image_root=args.image_root,
        max_length=args.max_length,
        eos_token_id=eos_token_id,
    )
    loader = DataLoader(
        dataset,
        batch_size=args.batch_size,
        shuffle=True,
        num_workers=0,
        collate_fn=partial(mod.collate_fn, pad_token_id=eos_token_id),
    )
    print(f"可训练参数: {sum(p.numel() for p in trainable)} | 训练样本: {len(dataset)} | "
          f"steps/epoch: {len(loader)} | device: {device}")

    for epoch in range(1, args.epochs + 1):
        model.train()
        total_loss = 0.0
        t0 = time.time()
        for step, batch in enumerate(loader, start=1):
            pixel_values = batch["pixel_values"].to(device)
            input_ids = batch["input_ids"].to(device)
            attention_mask = batch["attention_mask"].to(device)
            labels = batch["labels"].to(device)

            optimizer.zero_grad(set_to_none=True)
            _, loss, _ = model(
                pixel_values=pixel_values,
                input_ids=input_ids,
                attention_mask=attention_mask,
                labels=labels,
            )
            if loss is None or not torch.isfinite(loss):
                raise ValueError(f"训练 Loss 异常：{loss}")
            loss.backward()
            optimizer.step()
            total_loss += loss.detach().item()
            if step % 20 == 0 or step == len(loader):
                print(f"  epoch {epoch} step {step}/{len(loader)}  loss = {loss.item():.4f}")

        avg_loss = total_loss / max(len(loader), 1)
        torch.save(model.vision_projector.state_dict(), args.out)
        print(f"epoch {epoch}/{args.epochs}  avg loss = {avg_loss:.4f}  用时 {time.time() - t0:.0f}s  -> 已保存 {args.out}")


if __name__ == "__main__":
    main()
