// Start program of the HeyVox services: the Python heyvox is installed in, as its own program "HeyVox".
// macOS names the program in permission dialogs and binds the grant to it. HEYVOX_PYTHON is set by app.py.
#include <Python.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdlib.h>

int main(int argc, char **argv) {
    char raw[PATH_MAX], self[PATH_MAX];
    uint32_t size = sizeof raw;
    if (_NSGetExecutablePath(raw, &size) || !realpath(raw, self)) return 1;

    // Paths (site-packages, virtualenv) are computed from the real interpreter ...
    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    PyStatus s = PyConfig_SetBytesString(&config, &config.executable, HEYVOX_PYTHON);
    if (!PyStatus_Exception(s)) s = PyConfig_SetBytesArgv(&config, argc, argv);
    if (!PyStatus_Exception(s)) s = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(s)) Py_ExitStatusException(s);

    // ... but sys.executable is this program, so child processes and os.execv self-restarts stay "HeyVox".
    PyObject *path = PyUnicode_DecodeFSDefault(self);
    if (!path || PySys_SetObject("executable", path)) {
        PyErr_Print();
        return 1;
    }
    Py_DECREF(path);
    return Py_RunMain();
}
