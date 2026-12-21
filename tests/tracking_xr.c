/* Minimal OpenXR runtime for the Frame probe. Use the actual Khronos ABI. */
#include <stdint.h>
#include <string.h>
#include <time.h>
#include <openxr/openxr.h>

static int mode, event, samples, sessions, destroyed;
void scenario(int value) {
    mode = value;
    samples = event = sessions = destroyed = 0;
}
int counts(void) { return sessions * 100 + destroyed; }

XrResult xrEnumerateInstanceExtensionProperties(const char *layer, uint32_t capacity,
                                                uint32_t *count, XrExtensionProperties *out) {
    const char *names[] = {"XR_EXT_eye_gaze_interaction", "XR_EXT_hand_tracking",
                           "XR_MND_headless", "XR_KHR_convert_timespec_time"};
    *count = mode == 1 ? 0 : mode == 2 ? 2 : 4;
    for (unsigned i = 0; i < capacity; ++i) strcpy(out[i].extensionName, names[i]);
    return XR_SUCCESS;
}

XrResult xrCreateInstance(const XrInstanceCreateInfo *info, XrInstance *out) {
    if (info->applicationInfo.apiVersion != XR_MAKE_VERSION(1, 0, 0)) return XR_ERROR_API_VERSION_UNSUPPORTED;
    *out = (XrInstance)1;
    return XR_SUCCESS;
}
XrResult xrGetInstanceProperties(XrInstance instance, XrInstanceProperties *props) {
    props->runtimeVersion = XR_MAKE_VERSION(2, 19, 1);
    return XR_SUCCESS;
}
XrResult xrGetSystem(XrInstance instance, const XrSystemGetInfo *info, XrSystemId *out) {
    *out = 2;
    return XR_SUCCESS;
}
XrResult xrGetSystemProperties(XrInstance instance, XrSystemId id, XrSystemProperties *props) {
    if (id != 2) return XR_ERROR_SYSTEM_INVALID;
    for (XrBaseOutStructure *p = props->next; p; p = p->next) {
        if (p->type == XR_TYPE_SYSTEM_EYE_GAZE_INTERACTION_PROPERTIES_EXT)
            ((XrSystemEyeGazeInteractionPropertiesEXT *)p)->supportsEyeGazeInteraction = XR_TRUE;
        else if (p->type == XR_TYPE_SYSTEM_HAND_TRACKING_PROPERTIES_EXT)
            ((XrSystemHandTrackingPropertiesEXT *)p)->supportsHandTracking = mode != 3;
        else return XR_ERROR_VALIDATION_FAILURE;
    }
    return XR_SUCCESS;
}
XrResult xrCreateSession(XrInstance instance, const XrSessionCreateInfo *info, XrSession *out) {
    ++sessions;
    *out = (XrSession)3;
    return XR_SUCCESS;
}
XrResult xrCreateReferenceSpace(XrSession session, const XrReferenceSpaceCreateInfo *info, XrSpace *out) {
    if (info->referenceSpaceType != XR_REFERENCE_SPACE_TYPE_LOCAL ||
        info->poseInReferenceSpace.orientation.w != 1) return XR_ERROR_POSE_INVALID;
    *out = (XrSpace)4;
    return XR_SUCCESS;
}
XrResult xrBeginSession(XrSession session, const XrSessionBeginInfo *info) {
    return info->primaryViewConfigurationType == XR_VIEW_CONFIGURATION_TYPE_PRIMARY_STEREO ?
        XR_SUCCESS : XR_ERROR_VALIDATION_FAILURE;
}
XrResult xrPollEvent(XrInstance instance, XrEventDataBuffer *buffer) {
    XrEventDataSessionStateChanged *change = (void *)buffer;
    if (event == 0) change->state = XR_SESSION_STATE_READY;
    else if (event == 1 && mode != 4) change->state = XR_SESSION_STATE_FOCUSED;
    else if (mode == 5 && samples > 3) change->state = XR_SESSION_STATE_VISIBLE;
    else return XR_EVENT_UNAVAILABLE;
    event++;
    change->type = XR_TYPE_EVENT_DATA_SESSION_STATE_CHANGED;
    return XR_SUCCESS;
}
static XrResult create(XrSession session, const XrHandTrackerCreateInfoEXT *info, XrHandTrackerEXT *out) {
    *out = (XrHandTrackerEXT)(uintptr_t)info->hand;
    return XR_SUCCESS;
}
static XrResult convert(XrInstance instance, const struct timespec *now, XrTime *out) {
    *out = now->tv_sec * 1000000000LL + now->tv_nsec;
    return XR_SUCCESS;
}
static XrResult locate(XrHandTrackerEXT hand, const XrHandJointsLocateInfoEXT *info,
                       XrHandJointLocationsEXT *out) {
    if (out->jointCount != XR_HAND_JOINT_COUNT_EXT || info->baseSpace != (XrSpace)4)
        return XR_ERROR_VALIDATION_FAILURE;
    if (mode == 6) return XR_ERROR_TIME_INVALID;
    if ((uintptr_t)hand == XR_HAND_RIGHT_EXT) return XR_SUCCESS;
    samples++;
    out->isActive = XR_TRUE;
    XrHandJointLocationEXT *wrist = &out->jointLocations[XR_HAND_JOINT_WRIST_EXT];
    wrist->locationFlags = XR_SPACE_LOCATION_POSITION_VALID_BIT;
    if (samples == 2 || samples == 3 || samples == 6)
        wrist->locationFlags |= XR_SPACE_LOCATION_POSITION_TRACKED_BIT;
    wrist->pose.position.x = (samples == 3 ? 0.002f : samples == 6 ? 1.f : 0.f);
    return XR_SUCCESS;
}
XrResult xrGetInstanceProcAddr(XrInstance instance, const char *name, PFN_xrVoidFunction *out) {
    if (!strcmp(name, "xrCreateHandTrackerEXT")) *out = (PFN_xrVoidFunction)create;
    else if (!strcmp(name, "xrLocateHandJointsEXT")) *out = (PFN_xrVoidFunction)locate;
    else if (!strcmp(name, "xrConvertTimespecTimeToTimeKHR")) *out = (PFN_xrVoidFunction)convert;
    else return XR_ERROR_FUNCTION_UNSUPPORTED;
    return XR_SUCCESS;
}
XrResult xrDestroySession(XrSession session) { ++destroyed; return XR_SUCCESS; }
XrResult xrDestroyInstance(XrInstance instance) { ++destroyed; return XR_SUCCESS; }
