"""One-shot, read-only diagnostics on Steam Frame. Only summaries leave this process."""
import ctypes as C
import json
import math
import re
import sys
import time
from contextlib import ExitStack

LIB = '/opt/steamvr/bin/linuxarm64/'
Ptr, Int, UInt, U64 = C.c_void_p, C.c_int, C.c_uint32, C.c_uint64


# Valve openvr_capi.h v2.12.14. Use exactly IVRSystem_023 and IVRChaperone_004.
class Pose(C.Structure):
    _fields_ = [('matrix', C.c_float * 12), ('velocities', C.c_float * 6),
                ('result', Int), ('valid', C.c_bool), ('connected', C.c_bool)]


def pose_state(p):
    if not p.connected:
        return 'disconnected'
    if p.valid and p.result == 200:
        return 'tracked'
    return {100: 'calibrating', 101: 'calibration out of range', 201: 'out of range',
            300: 'rotation only'}.get(p.result, 'no valid pose')


def observe_devices(read, device_class, calibration):
    # Compare relative translation while stationary. Never bridge an invalid pose
    # or report a change for a device that appeared halfway through the check.
    devices, baseline, changes = {}, {}, {}
    poses = (Pose * 64)()
    for sample in range(21):
        if sample:
            time.sleep(.1)
        read(1, 0, poses, len(poses))  # standing coordinates, no prediction
        points = {2: {}, 3: {}}
        for slot, p in enumerate(poses):
            kind = device_class(slot)
            if kind not in points:
                if slot in devices:
                    devices[slot]['state'] = 'disconnected'
                continue
            state = pose_state(p)
            devices[slot] = dict(kind='controller' if kind == 2 else 'tracker', state=state)
            if state == 'tracked':
                point = tuple(p.matrix[3::4])
                if all(map(math.isfinite, point)):
                    points[kind][slot] = point
                else:
                    devices[slot]['state'] = 'no valid pose'
        for controller, a in points[2].items():
            for tracker, b in points[3].items():
                key = (controller, tracker)
                delta = tuple(x - y for x, y in zip(a, b))
                if not sample:
                    baseline[key] = delta
                    changes[key] = 0
                if key in changes:
                    changes[key] = max(changes[key], math.dist(baseline[key], delta))
        for c, t in list(changes):
            if c not in points[2] or t not in points[3]:
                del changes[c, t]
    return dict(room=calibration() if calibration else None,
                devices=[dict(slot=i, **d) for i, d in devices.items()],
                pairs=[dict(controller=c, tracker=t, mm=round(distance * 1000, 1))
                       for (c, t), distance in changes.items()])


def steamvr(vr):
    def interface(name):
        error = Int()
        table = vr.VR_GetGenericInterface(b'FnTable:' + name, C.byref(error))
        return table if not error.value else None

    vr.VR_GetGenericInterface.restype = C.POINTER(Ptr)
    vr.VR_GetGenericInterface.argtypes = [C.c_char_p, C.POINTER(Int)]
    system = interface(b'IVRSystem_023')
    if not system or not all(system[i] for i in (11, 19, 46)):
        return dict(error='SteamVR does not expose IVRSystem_023.')
    version = C.CFUNCTYPE(C.c_char_p)(system[46])() or b''
    room = interface(b'IVRChaperone_004')
    data = observe_devices(C.CFUNCTYPE(None, Int, C.c_float, C.POINTER(Pose), UInt)(system[11]),
                           C.CFUNCTYPE(Int, UInt)(system[19]),
                           C.CFUNCTYPE(Int)(room[0]) if room and room[0] else None)
    match = re.match(rb'\d+(?:\.\d+){1,3}', version)
    data['version'] = match[0].decode() if match else None
    return data


class Hand:
    """Keep only counters, a transient wrist point and running movement totals."""
    def __init__(self):
        self.first = self.lost = self.last_gap = self.previous = None
        self.drops = self.steps = 0
        self.motion = 0

    def sample(self, ms, wrist):
        if wrist is None:
            if self.first is not None and self.lost is None:
                self.lost = ms
                self.drops += 1
        elif self.first is None:
            self.first = ms
        elif self.lost is not None:
            self.last_gap = ms - self.lost
            self.lost = None
        else:
            self.steps += 1
            self.motion += math.dist(wrist, self.previous)
        self.previous = wrist

    def summary(self):
        return dict(firstMs=self.first, drops=self.drops, lastGapMs=self.last_gap,
                    stillLost=self.lost is not None,
                    meanStepMm=round(1000 * self.motion / self.steps, 2) if self.steps else None)


# Khronos OpenXR 1.0 Linux 64-bit ABI (openxr.h, openxr_platform.h).
# The first two members are common to all chainable structs.
def structure(name, *fields):
    return type(name, (C.Structure,), {'_fields_': [('type', Int), ('next', Ptr), *fields]})


Extension = structure('Extension', ('name', C.c_char * 128), ('version', UInt))
InstanceInfo = structure('InstanceInfo', ('flags', U64), ('app', C.c_char * 128), ('appVersion', UInt),
                         ('engine', C.c_char * 128), ('engineVersion', UInt), ('api', U64),
                         ('layers', UInt), ('layerNames', Ptr), ('count', UInt), ('names', C.POINTER(C.c_char_p)))
InstanceProperties = structure('InstanceProperties', ('version', U64), ('name', C.c_char * 128))
SystemInfo = structure('SystemInfo', ('form', Int))
SystemProperties = structure('SystemProperties', ('id', U64), ('vendor', UInt), ('name', C.c_char * 256),
                             ('graphics', UInt * 3), ('tracking', UInt * 2))
Support = structure('Support', ('supported', UInt))
SessionInfo = structure('SessionInfo', ('flags', U64), ('system', U64))
SpaceInfo = structure('SpaceInfo', ('space', Int), ('pose', C.c_float * 7))
BeginInfo = structure('BeginInfo', ('view', Int))
Event = structure('Event', ('data', C.c_byte * 4000))
SessionEvent = structure('SessionEvent', ('session', Ptr), ('state', Int), ('time', C.c_int64))
TrackerInfo = structure('TrackerInfo', ('side', Int), ('joints', Int))
LocateInfo = structure('LocateInfo', ('space', Ptr), ('time', C.c_int64))


class Joint(C.Structure):
    _fields_ = [('flags', U64), ('rotation', C.c_float * 4), ('position', C.c_float * 3), ('radius', C.c_float)]


Locations = structure('Locations', ('active', UInt), ('count', UInt), ('joints', C.POINTER(Joint)))
EYE = b'XR_EXT_eye_gaze_interaction'
HAND = b'XR_EXT_hand_tracking'
TIMING = (b'XR_MND_headless', b'XR_KHR_convert_timespec_time')


def check(result):
    if result != 0:
        raise RuntimeError(f'OpenXR unavailable or session interrupted (result {result}).')


def time_hands(xr, instance, system, cleanup):
    def function(name):
        address = Ptr()
        check(xr.xrGetInstanceProcAddr(instance, name, C.byref(address)))
        if not address.value:
            raise RuntimeError('OpenXR hand timing interface unavailable.')
        return C.CFUNCTYPE(Int, Ptr, Ptr, Ptr)(address.value)

    create = function(b'xrCreateHandTrackerEXT')
    locate = function(b'xrLocateHandJointsEXT')
    convert = function(b'xrConvertTimespecTimeToTimeKHR')
    session, space = Ptr(), Ptr()
    check(xr.xrCreateSession(instance, C.byref(SessionInfo(8, None, 0, system)), C.byref(session)))
    cleanup.callback(xr.xrDestroySession, session)  # destroys child spaces and trackers too
    ref = SpaceInfo(37, None, 2)  # LOCAL
    ref.pose[3] = 1
    check(xr.xrCreateReferenceSpace(session, C.byref(ref), C.byref(space)))
    trackers = [Ptr(), Ptr()]
    for side, tracker in enumerate(trackers, 1):
        check(create(session, C.byref(TrackerInfo(1000051001, None, side, 0)), C.byref(tracker)))

    hands = [Hand(), Hand()]
    ready_by = time.monotonic_ns() + 4_000_000_000
    start = previous = None
    samples = 0
    focused = False
    while True:
        event = Event(16)
        result = xr.xrPollEvent(instance, C.byref(event))
        if result != 4:  # XR_EVENT_UNAVAILABLE
            check(result)
            if event.type in (17, 49):  # instance loss or lost events
                raise RuntimeError('OpenXR session or events lost. Try again.')
            if event.type == 18:
                state = SessionEvent.from_buffer(event).state
                if state == 2:  # READY
                    check(xr.xrBeginSession(session, C.byref(BeginInfo(10, None, 2))))
                focused = state == 5
                if state >= 6 or (start is not None and not focused):
                    raise RuntimeError('Hand test interrupted. Keep the headset awake and try again.')
            continue
        now = time.monotonic_ns()
        if not focused:
            if now >= ready_by:
                raise RuntimeError('No focused headless session. Wear the headset and try again.')
        else:
            if start is None:
                start = now
            if previous is not None and now - previous > 250_000_000:
                raise RuntimeError('Hand sampling stalled. Try again when the Frame is less busy.')
            if now - start >= 12_000_000_000:
                break
            samples += 1
            previous = now
            stamp = (C.c_long * 2)(*divmod(now, 1_000_000_000))
            when = C.c_int64()
            check(convert(instance, C.byref(stamp), C.byref(when)))
            info = LocateInfo(1000051002, None, space.value, when.value)
            for tracker, hand in zip(trackers, hands):
                joints = (Joint * 26)()
                locations = Locations(1000051003, None, 0, len(joints), joints)
                check(locate(tracker, C.byref(info), C.byref(locations)))
                wrist = joints[1]
                # POSITION_VALID and POSITION_TRACKED. Ignore inferred poses.
                valid = locations.active and wrist.flags & 0xa == 0xa and all(map(math.isfinite, wrist.position))
                hand.sample(round((now - start) / 1e6), tuple(wrist.position) if valid else None)
        time.sleep(1 / 30)
    return dict(hands=[hand.summary() for hand in hands],
                intervalMs=round((previous - start) / (samples - 1) / 1e6, 1))


def openxr(xr, measure, cleanup):
    count = UInt()
    check(xr.xrEnumerateInstanceExtensionProperties(None, 0, C.byref(count), None))
    extensions = (Extension * count.value)()
    for ext in extensions:
        ext.type = 2
    check(xr.xrEnumerateInstanceExtensionProperties(None, count, C.byref(count), extensions))
    available = {ext.name for ext in extensions}
    enabled = [name for name in (EYE, HAND) if name in available]
    timing = HAND in enabled and all(name in available for name in TIMING)
    if timing and measure:
        enabled.extend(TIMING)
    names = (C.c_char_p * len(enabled))(*enabled)
    info = InstanceInfo(3, app=b'Frame Control diagnostics', api=1 << 48, count=len(enabled), names=names)
    instance, system = Ptr(), U64()
    check(xr.xrCreateInstance(C.byref(info), C.byref(instance)))
    cleanup.callback(xr.xrDestroyInstance, instance)
    runtime = InstanceProperties(32)
    check(xr.xrGetInstanceProperties(instance, C.byref(runtime)))
    check(xr.xrGetSystem(instance, C.byref(SystemInfo(4, None, 1)), C.byref(system)))
    props = SystemProperties(5)
    eye, hand = Support(1000030000), Support(1000051000)
    for name, feature in ((EYE, eye), (HAND, hand)):
        if name in enabled:
            feature.next = props.next
            props.next = C.addressof(feature)
    check(xr.xrGetSystemProperties(instance, system, C.byref(props)))
    v = runtime.version
    data = dict(version=f'{v >> 48}.{v >> 32 & 65535}.{v & 0xffffffff}',
                eye=bool(eye.supported) if EYE in enabled else None,
                hand=bool(hand.supported) if HAND in enabled else None,
                timing=bool(timing and hand.supported))
    if measure and data['timing']:
        try:
            data.update(time_hands(xr, instance, system.value, cleanup))
        except RuntimeError as exc:
            data['problem'] = str(exc)
    return data


def diagnose(measure):
    try:
        vr = C.CDLL(LIB + 'libopenvr_api.so')
    except OSError:
        return dict(error='Steam Frame OpenVR runtime unavailable on this device.')
    error = Int()
    vr.VR_InitInternal2.argtypes = [C.POINTER(Int), Int, C.c_char_p]
    vr.VR_InitInternal2(C.byref(error), 3, None)  # background, never start SteamVR
    if error.value:
        return dict(error='Cannot connect to SteamVR. Wake the Frame and retry.')
    with ExitStack() as cleanup:
        cleanup.callback(vr.VR_ShutdownInternal)
        vr_data = steamvr(vr) if not measure else {}
        try:
            xr = C.CDLL(LIB + 'libopenxr_loader.so')
            xr_data = openxr(xr, measure, cleanup)
        except (OSError, AttributeError):
            xr_data = dict(error='OpenXR loader unavailable on this Frame.')
        except RuntimeError as exc:
            xr_data = dict(error=str(exc))
        return dict(vr=vr_data, xr=xr_data)


if __name__ == '__main__':
    print(json.dumps(diagnose(sys.argv[1:] == ['hands'])))
