"""Shared data and training steps for seminar notebooks 13 and 14."""
from collections import Counter
import csv
import json
import math
from pathlib import Path
import random
from tempfile import mkdtemp


SPLITS = ("train", "validation", "test")


def csv_rows(path, required):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not required.issubset(reader.fieldnames or ()):
            raise ValueError(f"{path.name} needs columns {sorted(required)}.")
        return list(reader)


def index_rows(rows, key, description):
    indexed = {}
    for row in rows:
        value = row.get(key)
        if not isinstance(value, str) or not value or value != value.strip() or value in indexed:
            raise ValueError(f"{description}: expected unique {key} values as non-empty strings.")
        indexed[value] = row
    return indexed


def label_key(value):
    if isinstance(value, str) and value and value == value.strip():
        return value
    if type(value) is int:
        return str(value)
    if type(value) is float and math.isfinite(value):
        return str(int(value)) if value.is_integer() else str(value)
    raise ValueError("Labels must be non-empty strings or finite numbers.")


def study_examples(gold_path, mapping_path, corpus_path, source_column, input_column,
                   group_column, study, field, labels, allow_provisional):
    if gold_path.name == "provisional-gold.jsonl" and not allow_provisional:
        raise ValueError("Review notebook 09's coverage manifest before enabling provisional gold.")
    with gold_path.open(encoding="utf-8-sig") as stream:
        gold = index_rows([json.loads(line) for line in stream if line.strip()],
                          "item_id", "Gold export")
    if any(row.get("study") != study or row.get("status") not in {"consensus", "adjudicated", "majority"}
           or not isinstance(row.get("answers"), dict) for row in gold.values()):
        raise ValueError("Use notebook 09's resolved gold export for the configured study.")
    mapping = index_rows(csv_rows(mapping_path, {"item_id", source_column}), "item_id", "Study mapping")
    index_rows(mapping.values(), source_column, "Study mapping")
    corpus = index_rows(csv_rows(corpus_path, {source_column, input_column, group_column, "Post ID"}),
                        source_column, "Corpus table")

    examples = []
    skipped = 0
    for item_id, row in gold.items():
        value = row["answers"].get(field)
        if value is None or value == "":
            skipped += 1
            continue
        label = label_key(value)
        if label not in labels:
            raise ValueError(f"Gold item {item_id!r} has a label outside LABELS for {field!r}.")
        source_id = mapping.get(item_id, {}).get(source_column)
        if source_id not in corpus:
            raise ValueError(f"Gold item {item_id!r} is missing from the mapping or corpus table.")
        source = corpus[source_id]
        if not source[group_column] or not source["Post ID"]:
            raise ValueError(f"Gold item {item_id!r} has a missing group or Post ID.")
        examples.append({
            "item_id": item_id, "source_id": source_id, "post_id": source["Post ID"],
            "group": source[group_column], "input": source[input_column], "label": label,
        })
    print(f"Gold cases with a label: {len(examples)}. Cases without this label field: {skipped}.")
    return examples


def partition(examples, labels, seed, split_path=None):
    if split_path is not None:
        assignments = index_rows(csv_rows(split_path, {"item_id", "split"}), "item_id", "Split file")
        missing = {row["item_id"] for row in examples} - assignments.keys()
        if missing:
            raise ValueError(f"The split file lacks assignments for {len(missing)} labeled items.")
        splits = [assignments[row["item_id"]]["split"] for row in examples]
    elif examples and all("split" in row for row in examples):
        splits = [row["split"] for row in examples]
    else:
        groups = sorted({row["group"] for row in examples})
        if len(groups) < 3:
            raise ValueError("At least three independent groups are required for train, validation and test.")
        random.Random(seed).shuffle(groups)
        held_out = max(1, round(0.2 * len(groups)))
        assignments = {
            group: "test" if i < held_out else "validation" if i < 2 * held_out else "train"
            for i, group in enumerate(groups)
        }
        splits = [assignments[row["group"]] for row in examples]

    partitioned = {split: [] for split in SPLITS}
    group_splits, post_splits = {}, {}
    for row, split in zip(examples, splits):
        if split not in partitioned:
            raise ValueError(f"Unknown split {split!r}. Use train, validation or test.")
        if (group_splits.setdefault(row["group"], split) != split
                or post_splits.setdefault(row["post_id"], split) != split):
            raise ValueError("A post or split group appears in more than one partition.")
        partitioned[split].append(row)
    if any(not rows for rows in partitioned.values()):
        raise ValueError("Each split needs at least one labeled item.")
    if set(labels) != {row["label"] for row in partitioned["train"]}:
        raise ValueError("The training split must include every codebook label. Review the split assignments.")
    return partitioned


def train_and_predict(model, data, encode, usable, labels, *, epochs, batch_size, learning_rate, demo):
    """Select weights on validation, then predict once on held-out items."""
    import torch

    if epochs < 1 or batch_size < 1 or learning_rate <= 0:
        raise ValueError("Use positive epochs, batch size and learning rate.")
    for split in ("train", "validation"):
        usable_rows = [row for row in data[split] if usable(row["input"])]
        if len(usable_rows) != len(data[split]):
            raise ValueError(f"{split} has missing or unreadable inputs. Review the original study mapping.")
    label_ids = {label: i for i, label in enumerate(labels)}
    device = torch.device("cuda" if torch.cuda.is_available() and not demo else "cpu")
    model.to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate)

    def batches(rows, shuffle=False):
        for batch in torch.utils.data.DataLoader(
                rows, batch_size=batch_size, shuffle=shuffle, collate_fn=list):
            yield batch

    def model_inputs(batch):
        return {key: value.to(device) for key, value in encode([row["input"] for row in batch]).items()}

    @torch.no_grad()
    def predict(rows):
        model.eval()
        return [labels[index] for batch in batches(rows)
                for index in model(**model_inputs(batch)).logits.argmax(dim=-1).tolist()]

    def macro_f1(rows, choices):
        gold = Counter(row["label"] for row in rows)
        predicted = Counter(choices)
        hits = Counter(row["label"] for row, choice in zip(rows, choices) if row["label"] == choice)
        return sum(2 * hits[label] / (count + predicted[label])
                   for label, count in gold.items()) / len(gold)

    best_score = -1
    best_weights = None
    history = []
    for epoch in range(1, epochs + 1):
        model.train()
        total_loss = 0.0
        for batch in batches(data["train"], shuffle=True):
            target = torch.tensor([label_ids[row["label"]] for row in batch], device=device)
            optimizer.zero_grad(set_to_none=True)
            loss = model(**model_inputs(batch), labels=target).loss
            loss.backward()
            optimizer.step()
            total_loss += loss.item() * len(batch)
        score = macro_f1(data["validation"], predict(data["validation"]))
        history.append({"epoch": epoch, "train_loss": total_loss / len(data["train"]),
                        "validation_macro_f1": score})
        print(f"Epoch {epoch}: loss {history[-1]['train_loss']:.3f}, validation macro-F1 {score:.3f}")
        if score > best_score:
            best_score = score
            best_weights = {key: value.detach().to(device="cpu", copy=True)
                            for key, value in model.state_dict().items()}

    model.load_state_dict(best_weights)
    test_rows = [row for row in data["test"] if usable(row["input"])]
    predictions = dict(zip([row["item_id"] for row in test_rows], predict(test_rows)))
    return predictions, history, str(device)


def export_run(root, study, field, source_table, data, predictions, settings):
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix="run-", dir=root))
    rows = [
        {
            "run_id": directory.name, "study": study, "field_id": field,
            "item_id": row["item_id"], "source_table": source_table, "source_id": row["source_id"],
            "post_id": row["post_id"], "predicted_label": predictions.get(row["item_id"]),
            "status": "ok" if row["item_id"] in predictions else "invalid_input",
            "error_type": None if row["item_id"] in predictions else "missing_or_unreadable_input",
        }
        for row in data["test"]
    ]
    with (directory / "predictions.jsonl").open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    with (directory / "predictions.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    with (directory / "split.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["item_id", "split"])
        writer.writerows((row["item_id"], split) for split, cases in data.items() for row in cases)
    (directory / "test_draft.json").write_text(json.dumps({
        "version": 1, "title": f"{study} held-out test items", "source": source_table,
        "item_ids": [row["item_id"] for row in data["test"]],
    }, indent=2) + "\n", encoding="utf-8")
    (directory / "settings.json").write_text(
        json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if settings["demo"]:
        with (directory / "demo_gold.jsonl").open("w", encoding="utf-8") as stream:
            for row in data["test"]:
                record = {
                    "study": study, "item_id": row["item_id"], "status": "consensus",
                    "answers": {field: row["label"]},
                }
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    return directory
