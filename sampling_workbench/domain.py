from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

BOX_COUNT = 8


class SplitPlanError(ValueError):
    pass


@dataclass(frozen=True)
class PhysicalItem:
    item_id: str
    physical_no: str
    batch_id: str
    batch_name: str
    ordinal: int
    specification: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "physical_no": self.physical_no,
            "batch_id": self.batch_id,
            "batch_name": self.batch_name,
            "ordinal": self.ordinal,
            "specification": self.specification,
        }


@dataclass(frozen=True)
class Package:
    package_id: str
    package_code: str
    batch_id: str
    kind: str
    index: int | None
    items: tuple[PhysicalItem, ...]

    @property
    def item_count(self) -> int:
        return len(self.items)

    @property
    def is_empty(self) -> bool:
        return not self.items

    def to_dict(self, include_items: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "package_id": self.package_id,
            "package_code": self.package_code,
            "batch_id": self.batch_id,
            "kind": self.kind,
            "index": self.index,
            "item_count": self.item_count,
            "is_empty": self.is_empty,
            "physical_numbers": [item.physical_no for item in self.items],
            "item_ids": [item.item_id for item in self.items],
        }
        if include_items:
            data["items"] = [item.to_dict() for item in self.items]
        return data


@dataclass
class OriginalBatch:
    batch_id: str
    name: str
    category: str
    specification: str
    items: tuple[PhysicalItem, ...]
    original_package: Package
    split_counts: tuple[int, ...]
    split_packages: tuple[Package, ...]

    @property
    def item_count(self) -> int:
        return len(self.items)

    @property
    def empty_split_boxes(self) -> list[Package]:
        return [box for box in self.split_packages if box.is_empty]

    def replace_split(self, counts: Sequence[int]) -> "OriginalBatch":
        normalized = validate_split_counts(counts, self.item_count)
        packages = build_split_packages(self, normalized)
        return OriginalBatch(
            batch_id=self.batch_id,
            name=self.name,
            category=self.category,
            specification=self.specification,
            items=self.items,
            original_package=self.original_package,
            split_counts=normalized,
            split_packages=packages,
        )

    def to_dict(self, include_items: bool = False) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "name": self.name,
            "category": self.category,
            "specification": self.specification,
            "item_count": self.item_count,
            "original_package": self.original_package.to_dict(include_items),
            "split_counts": list(self.split_counts),
            "split_packages": [box.to_dict(include_items) for box in self.split_packages],
            "empty_box_ids": [box.package_id for box in self.empty_split_boxes],
            "partition": partition_check(self),
        }


BATCH_SPECS: tuple[dict[str, Any], ...] = (
    {
        "batch_id": "PB-A",
        "name": "A 类原批｜标准螺栓",
        "category": "标准紧固件",
        "specification": "M8×30 镀锌",
        "prefix": "A",
        "item_count": 160,
        "split_counts": (20, 20, 20, 20, 20, 20, 20, 20),
    },
    {
        "batch_id": "PB-B",
        "name": "B 类原批｜混装接头",
        "category": "管路接头",
        "specification": "DN15 混规格",
        "prefix": "B",
        "item_count": 120,
        "split_counts": (24, 18, 16, 15, 13, 12, 12, 10),
    },
    {
        "batch_id": "PB-C",
        "name": "C 类原批｜小件样品",
        "category": "精密小件",
        "specification": "φ6 不锈钢件",
        "prefix": "C",
        "item_count": 84,
        "split_counts": (18, 16, 14, 12, 10, 8, 6, 0),
    },
)


def validate_split_counts(counts: Sequence[int], item_count: int) -> tuple[int, ...]:
    try:
        normalized = tuple(int(value) for value in counts)
    except (TypeError, ValueError) as exc:
        raise SplitPlanError("八个小箱的数量必须是整数") from exc
    if len(normalized) != BOX_COUNT:
        raise SplitPlanError(f"必须恰好拆成 {BOX_COUNT} 个小箱，当前为 {len(normalized)} 个")
    if any(value < 0 for value in normalized):
        raise SplitPlanError("小箱数量不能为负数；数量 0 表示空箱")
    if sum(normalized) != item_count:
        raise SplitPlanError(
            f"八箱数量之和为 {sum(normalized)}，必须等于原批实物数 {item_count}"
        )
    return normalized


def build_physical_items(spec: dict[str, Any]) -> tuple[PhysicalItem, ...]:
    prefix = str(spec["prefix"])
    batch_id = str(spec["batch_id"])
    batch_name = str(spec["name"])
    specification = str(spec["specification"])
    count = int(spec["item_count"])
    return tuple(
        PhysicalItem(
            item_id=f"{batch_id}-ITEM-{ordinal + 1:04d}",
            physical_no=f"PHY-{prefix}-{ordinal + 1:05d}",
            batch_id=batch_id,
            batch_name=batch_name,
            ordinal=ordinal,
            specification=specification,
        )
        for ordinal in range(count)
    )


def build_split_packages(
    batch: OriginalBatch | dict[str, Any],
    counts: Sequence[int],
) -> tuple[Package, ...]:
    if isinstance(batch, OriginalBatch):
        batch_id = batch.batch_id
        items = batch.items
    else:
        batch_id = str(batch["batch_id"])
        items = build_physical_items(batch)

    normalized = validate_split_counts(counts, len(items))
    packages: list[Package] = []
    cursor = 0
    for index, count in enumerate(normalized):
        box_items = items[cursor : cursor + count]
        cursor += count
        packages.append(
            Package(
                package_id=f"{batch_id}-S{index + 1:02d}",
                package_code=f"小箱 {index + 1:02d}",
                batch_id=batch_id,
                kind="split",
                index=index,
                items=box_items,
            )
        )
    return tuple(packages)


def build_batch(spec: dict[str, Any]) -> OriginalBatch:
    items = build_physical_items(spec)
    batch_id = str(spec["batch_id"])
    original = Package(
        package_id=f"{batch_id}-ORIG",
        package_code="原包装大箱",
        batch_id=batch_id,
        kind="original",
        index=None,
        items=items,
    )
    counts = tuple(int(value) for value in spec["split_counts"])
    split = build_split_packages(
        {**spec, "item_count": len(items)}, counts
    )
    return OriginalBatch(
        batch_id=batch_id,
        name=str(spec["name"]),
        category=str(spec["category"]),
        specification=str(spec["specification"]),
        items=items,
        original_package=original,
        split_counts=counts,
        split_packages=split,
    )


def build_demo_batches() -> dict[str, OriginalBatch]:
    return {spec["batch_id"]: build_batch(spec) for spec in BATCH_SPECS}


def partition_check(batch: OriginalBatch) -> dict[str, Any]:
    original_ids = [item.item_id for item in batch.items]
    assigned_ids: list[str] = []
    empty_boxes: list[str] = []
    box_counts: dict[str, int] = {}
    for box in batch.split_packages:
        ids = [item.item_id for item in box.items]
        assigned_ids.extend(ids)
        box_counts[box.package_id] = len(ids)
        if box.is_empty:
            empty_boxes.append(box.package_id)

    original_set = set(original_ids)
    assigned_set = set(assigned_ids)
    return {
        "original_item_count": len(original_ids),
        "assigned_item_count": len(assigned_ids),
        "unique_assigned_item_count": len(assigned_set),
        "missing_item_ids": sorted(original_set - assigned_set),
        "extra_item_ids": sorted(assigned_set - original_set),
        "duplicate_item_ids": sorted(
            {item_id for item_id in assigned_ids if assigned_ids.count(item_id) > 1}
        ),
        "exact_partition": original_set == assigned_set and len(assigned_ids) == len(original_ids),
        "empty_box_ids": empty_boxes,
        "box_counts": box_counts,
    }


def iter_all_items(batches: Iterable[OriginalBatch]) -> Iterable[PhysicalItem]:
    for batch in batches:
        yield from batch.items
