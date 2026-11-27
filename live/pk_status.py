"""PK 状态。"""
from pb import _safe_int


class PKStatus:
    def __init__(self):
        self.pk_id = 0
        self.my_name = "我"
        self.my_uid = 0
        self.my_room_id = 0
        self.my_face = ""
        self.my_votes = 0
        self.oppo_name = "对手"
        self.oppo_uid = 0
        self.oppo_room_id = 0
        self.oppo_face = ""
        self.oppo_votes = 0
        self.active = False
        self.last_output = None
        self.members = []
        self.session_id = ""

    def start(self, pk_id=0, my_name="", oppo_name="", **kwargs):
        if pk_id:
            self.pk_id = int(pk_id)
        if my_name:
            self.my_name = my_name
        if oppo_name:
            self.oppo_name = oppo_name
        for k in ("my_uid", "my_room_id", "my_face", "my_votes",
                  "oppo_uid", "oppo_room_id", "oppo_face", "oppo_votes"):
            if k in kwargs and kwargs[k] is not None:
                setattr(self, k, kwargs[k])
        self.active = True
        self.last_output = None

    def update_from_dict(self, data):
        if not self.active:
            return
        data = data or {}
        new_pk_id = data.get("pk_id")
        if new_pk_id:
            self.pk_id = int(new_pk_id)
        for k in ("my_votes", "oppo_votes"):
            if k in data:
                setattr(self, k, _safe_int(data[k]))
        sid = data.get("session_id")
        if sid:
            self.session_id = str(sid)
        for k in ("my_name", "my_uid", "my_room_id", "my_face",
                  "oppo_name", "oppo_uid", "oppo_room_id",
                  "oppo_face"):
            if k in data and data[k] not in (None, "", 0):
                setattr(self, k, data[k])

    def update_members(self, members, session_id="", my_room_id=0):
        self.members = list(members or [])
        if session_id:
            self.session_id = session_id
        if not self.members:
            return
        my_room = my_room_id or self.my_room_id or self.oppo_room_id
        my_m = None
        if my_room:
            for m in self.members:
                if _safe_int(m.get("room_id", 0)) == my_room:
                    my_m = m
                    break
        if my_m is None:
            try:
                my_m = min(self.members,
                           key=lambda x: _safe_int(x.get("position", 999)))
            except Exception:
                my_m = self.members[0]
        if my_m:
            self.my_name = my_m.get("uname", self.my_name) or self.my_name
            self.my_uid = _safe_int(my_m.get("uid", self.my_uid))
            self.my_room_id = _safe_int(my_m.get("room_id", self.my_room_id))
            self.my_face = my_m.get("face", self.my_face) or self.my_face
            self.my_votes = _safe_int(my_m.get("votes", self.my_votes))
        oppo = None
        for m in self.members:
            if m is my_m:
                continue
            if oppo is None or \
                    _safe_int(m.get("votes", 0)) > _safe_int(oppo.get("votes", 0)):
                oppo = m
        if oppo:
            self.oppo_name = oppo.get("uname", self.oppo_name) or self.oppo_name
            self.oppo_uid = _safe_int(oppo.get("uid", self.oppo_uid))
            self.oppo_room_id = _safe_int(oppo.get("room_id", self.oppo_room_id))
            self.oppo_face = oppo.get("face", self.oppo_face) or self.oppo_face
            self.oppo_votes = _safe_int(oppo.get("votes", self.oppo_votes))

    def end(self):
        self.active = False
        self.pk_id = 0
        self.my_votes = 0
        self.oppo_votes = 0
        self.members = []
        self.session_id = ""
        self.last_output = None

    def to_dict(self):
        return {
            "active": self.active,
            "pk_id": self.pk_id,
            "my_name": self.my_name, "my_uid": self.my_uid,
            "my_room_id": self.my_room_id, "my_face": self.my_face,
            "my_votes": self.my_votes,
            "oppo_name": self.oppo_name, "oppo_uid": self.oppo_uid,
            "oppo_room_id": self.oppo_room_id, "oppo_face": self.oppo_face,
            "oppo_votes": self.oppo_votes,
            "members": list(self.members), "session_id": self.session_id,
        }

    def should_output(self, key, *args):
        sig = f"{key}_{args}"
        if sig == self.last_output:
            return False
        self.last_output = sig
        return True