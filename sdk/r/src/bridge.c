#define R_NO_REMAP
#include <stdlib.h>
#include <R.h>
#include <Rinternals.h>
#include <R_ext/Rdynload.h>
#include <R_ext/Visibility.h>

#if defined(_WIN32)
#include <windows.h>
typedef HMODULE Library;
#define close_library FreeLibrary
#define lookup_symbol GetProcAddress
#else
#include <dlfcn.h>
typedef void *Library;
#define close_library dlclose
#define lookup_symbol dlsym
#endif

typedef char *(*CourierCall)(const char *);
typedef void (*CourierFree)(char *);

typedef struct {
    Library library;
    CourierCall call;
    CourierFree release;
} CourierBridge;

typedef struct {
    char *json;
    CourierFree release;
} CourierResponse;

static Library open_library(const char *path) {
#if defined(_WIN32)
    int length = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, NULL, 0);
    if (length <= 0) {
        Rf_error("Invalid UTF-8 path to the Courier native library");
    }
    wchar_t *wide = (wchar_t *) R_alloc((size_t) length, sizeof(wchar_t));
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, wide, length)) {
        Rf_error("Could not read the path to the Courier native library");
    }
    return LoadLibraryW(wide);
#else
    return dlopen(path, RTLD_NOW | RTLD_LOCAL);
#endif
}

static void finalize_bridge(SEXP pointer) {
    CourierBridge *bridge = R_ExternalPtrAddr(pointer);
    if (bridge != NULL) {
        close_library(bridge->library);
        free(bridge);
        R_ClearExternalPtr(pointer);
    }
}

static SEXP courier_ffi_open(SEXP path) {
    SEXP pointer = PROTECT(R_MakeExternalPtr(NULL, R_NilValue, R_NilValue));
    Library library = open_library(Rf_translateCharUTF8(Rf_asChar(path)));
    if (library == NULL) {
        Rf_error("Could not load the Courier native library for this R platform");
    }

    CourierCall call = (CourierCall) lookup_symbol(library, "courier_call");
    CourierFree release = (CourierFree) lookup_symbol(library, "courier_free");
    if (call == NULL || release == NULL) {
        close_library(library);
        Rf_error("The Courier native library has no compatible binding");
    }

    CourierBridge *bridge = malloc(sizeof(*bridge));
    if (bridge == NULL) {
        close_library(library);
        Rf_error("Could not allocate the Courier native binding");
    }
    *bridge = (CourierBridge) {library, call, release};
    R_SetExternalPtrAddr(pointer, bridge);
    R_RegisterCFinalizerEx(pointer, finalize_bridge, TRUE);
    UNPROTECT(1);
    return pointer;
}

static SEXP response_as_string(void *data) {
    CourierResponse *response = data;
    return Rf_ScalarString(Rf_mkCharCE(response->json, CE_UTF8));
}

static void release_response(void *data, Rboolean jumped) {
    (void) jumped;
    CourierResponse *response = data;
    response->release(response->json);
}

static SEXP courier_ffi_request(SEXP pointer, SEXP request) {
    CourierBridge *bridge = R_ExternalPtrAddr(pointer);
    if (bridge == NULL) {
        Rf_error("The Courier native binding is unavailable");
    }
    SEXP continuation = PROTECT(R_MakeUnwindCont());
    CourierResponse response = {
        bridge->call(Rf_translateCharUTF8(Rf_asChar(request))),
        bridge->release
    };
    if (response.json == NULL) {
        Rf_error("The Courier native library returned no response");
    }
    SEXP result = R_UnwindProtect(response_as_string, &response, release_response,
                                  &response, continuation);
    if (result == continuation) {
        R_ContinueUnwind(continuation);
    }
    UNPROTECT(1);
    return result;
}

static const R_CallMethodDef methods[] = {
    {"courier_ffi_open", (DL_FUNC) &courier_ffi_open, 1},
    {"courier_ffi_request", (DL_FUNC) &courier_ffi_request, 2},
    {NULL, NULL, 0}
};

void attribute_visible R_init_courier(DllInfo *dll) {
    R_registerRoutines(dll, NULL, methods, NULL, NULL);
    R_useDynamicSymbols(dll, FALSE);
    R_forceSymbols(dll, TRUE);
}
