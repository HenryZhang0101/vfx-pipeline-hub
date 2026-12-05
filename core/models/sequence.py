from typing import Any, Dict, List, Optional

from core.models.shot import Shot


class Sequence:
    """Represents a sequence (e.g. 'R01') grouping Shots and editorial timeline/EDL metadata in a Project."""

    def __init__(
        self,
        name: str,
        shots: Optional[List[Shot]] = None,
        timelines: Optional[List[str]] = None,
        timeline: str = "",
        edl_path: str = "",
    ):
        self.name = str(name or "").strip()
        self._timelines: List[str] = []
        for t in (timelines or []):
            self.add_timeline(t)
        if timeline:
            self.add_timeline(timeline)
        self.edl_path = str(edl_path or "").strip()
        self.shots: Dict[str, Shot] = {}
        for sh in (shots or []):
            self.add_shot(sh)

    @property
    def timelines(self) -> List[str]:
        """Sorted unique Resolve timelines referenced by this sequence (derived from shots when present)."""
        shot_tls = {s.timeline for s in self.shots.values() if s.timeline}
        if shot_tls:
            return sorted(shot_tls)
        return sorted({t for t in self._timelines if t})

    @timelines.setter
    def timelines(self, values: Optional[List[str]]) -> None:
        self._timelines = []
        for t in (values or []):
            self.add_timeline(t)

    @property
    def timeline(self) -> str:
        """Backwards-compatible primary timeline accessor."""
        tls = self.timelines
        return tls[0] if tls else ""

    @timeline.setter
    def timeline(self, val: str) -> None:
        cleaned = str(val or "").strip()
        if cleaned:
            self.add_timeline(cleaned)

    def add_timeline(self, timeline_name: str) -> None:
        cleaned = str(timeline_name or "").strip()
        if cleaned and cleaned not in self._timelines:
            self._timelines.append(cleaned)

    def remove_timeline(self, timeline_name: str) -> None:
        cleaned = str(timeline_name or "").strip()
        if cleaned:
            self._timelines = [t for t in self._timelines if t != cleaned]

    def add_shot(self, shot: Shot) -> None:
        if not shot.shot_id:
            return
        self.shots[shot.shot_id] = shot
        if shot.timeline:
            self.add_timeline(shot.timeline)

    def get_shot(self, shot_id: str) -> Optional[Shot]:
        return self.shots.get(shot_id)

    def remove_shot(self, shot_id: str) -> Optional[Shot]:
        return self.shots.pop(shot_id, None)

    def list_shots(self) -> List[Shot]:
        return [self.shots[k] for k in sorted(self.shots.keys())]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "timelines": self.timelines,
            "edl_path": self.edl_path,
            "shots": [s.to_dict() for s in self.list_shots()],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Sequence":
        raw_timelines = data.get("timelines")
        legacy_tl = str(data.get("timeline") or "").strip()
        is_legacy_schema = bool(legacy_tl and "timelines" not in data)

        timelines: List[str] = []
        if isinstance(raw_timelines, list):
            for t in raw_timelines:
                cleaned = str(t or "").strip()
                if cleaned and cleaned not in timelines:
                    timelines.append(cleaned)
        if legacy_tl and legacy_tl not in timelines:
            timelines.append(legacy_tl)

        shots: List[Shot] = []
        for raw_s in data.get("shots", []):
            if not isinstance(raw_s, dict):
                continue
            sh = Shot.from_dict(raw_s)
            if is_legacy_schema and not sh.timeline and "timeline" not in raw_s:
                sh.timeline = legacy_tl
            shots.append(sh)

        return cls(
            name=data.get("name", ""),
            shots=shots,
            timelines=timelines,
            edl_path=data.get("edl_path", ""),
        )
