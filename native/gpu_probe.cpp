#include <windows.h>
#include <vulkan/vulkan.h>

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <iterator>
#include <vector>

namespace {

struct Library {
    HMODULE handle = LoadLibraryExW(L"vulkan-1.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
    ~Library() { if (handle) FreeLibrary(handle); }
};

struct Instance {
    VkInstance handle = VK_NULL_HANDLE;
    PFN_vkDestroyInstance destroy = nullptr;
    ~Instance() { if (destroy) destroy(handle, nullptr); }
};

template <typename T, typename Enumerate>
std::vector<T> enumerate(Enumerate query) {
    std::vector<T> items;
    for (int attempt = 0; attempt < 3; ++attempt) {
        std::uint32_t count = 0;
        if (query(&count, static_cast<T*>(nullptr)) != VK_SUCCESS || count == 0) break;
        items.resize(count);
        const auto result = query(&count, items.data());
        if (result == VK_SUCCESS) {
            items.resize(count);
            return items;
        }
        if (result != VK_INCOMPLETE) break;
    }
    return {};
}

const char* device_type(VkPhysicalDeviceType type) {
    switch (type) {
        case VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU: return "discrete";
        case VK_PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU: return "integrated";
        case VK_PHYSICAL_DEVICE_TYPE_VIRTUAL_GPU: return "virtual";
        case VK_PHYSICAL_DEVICE_TYPE_CPU: return "cpu";
        default: return "other";
    }
}

constexpr char hex[] = "0123456789abcdef";

void write_uuid(const std::uint8_t (&uuid)[VK_UUID_SIZE]) {
    if (std::all_of(std::begin(uuid), std::end(uuid), [](auto byte) { return byte == 0; })) return;
    for (std::size_t i = 0; i < VK_UUID_SIZE; ++i) {
        if (i == 4 || i == 6 || i == 8 || i == 10) std::cout.put('-');
        std::cout.put(hex[uuid[i] >> 4]).put(hex[uuid[i] & 15]);
    }
}

void write_json_string(const char* utf8) {
    std::cout.put('"');
    for (auto p = reinterpret_cast<const unsigned char*>(utf8); *p; ++p) {
        const auto byte = *p;
        if (byte == '\\' || byte == '"') {
            std::cout.put('\\').put(static_cast<char>(byte));
        } else if (byte < 32) {
            std::cout << "\\u00" << hex[byte >> 4] << hex[byte & 15];
        } else {
            std::cout.put(static_cast<char>(byte));
        }
    }
    std::cout.put('"');
}

void write_devices() {
    Library loader;
    if (!loader.handle) return;
    const auto proc = reinterpret_cast<PFN_vkGetInstanceProcAddr>(
        GetProcAddress(loader.handle, "vkGetInstanceProcAddr"));
    if (!proc) return;
    const auto create = reinterpret_cast<PFN_vkCreateInstance>(proc(nullptr, "vkCreateInstance"));
    if (!create) return;
    const auto get_version = reinterpret_cast<PFN_vkEnumerateInstanceVersion>(
        proc(nullptr, "vkEnumerateInstanceVersion"));
    std::uint32_t version = VK_API_VERSION_1_0;
    if (get_version && get_version(&version) != VK_SUCCESS) return;

    VkApplicationInfo app{};
    app.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
    app.pApplicationName = "Hooman Voice GPU Probe";
    app.apiVersion = version;
    VkInstanceCreateInfo create_info{};
    create_info.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
    create_info.pApplicationInfo = &app;
    Instance instance;
    if (create(&create_info, nullptr, &instance.handle) != VK_SUCCESS) return;
    const auto get = [&](const char* name) { return proc(instance.handle, name); };
    instance.destroy = reinterpret_cast<PFN_vkDestroyInstance>(get("vkDestroyInstance"));
    const auto get_devices = reinterpret_cast<PFN_vkEnumeratePhysicalDevices>(get("vkEnumeratePhysicalDevices"));
    const auto get_properties = reinterpret_cast<PFN_vkGetPhysicalDeviceProperties>(get("vkGetPhysicalDeviceProperties"));
    const auto get_memory = reinterpret_cast<PFN_vkGetPhysicalDeviceMemoryProperties>(get("vkGetPhysicalDeviceMemoryProperties"));
    const auto get_extensions = reinterpret_cast<PFN_vkEnumerateDeviceExtensionProperties>(get("vkEnumerateDeviceExtensionProperties"));
    if (!get_devices || !get_properties || !get_memory) return;

    const auto get_properties2 = version >= VK_API_VERSION_1_1
        ? reinterpret_cast<PFN_vkGetPhysicalDeviceProperties2>(get("vkGetPhysicalDeviceProperties2")) : nullptr;
    const auto get_memory2 = version >= VK_API_VERSION_1_1
        ? reinterpret_cast<PFN_vkGetPhysicalDeviceMemoryProperties2>(get("vkGetPhysicalDeviceMemoryProperties2")) : nullptr;

    const auto devices = enumerate<VkPhysicalDevice>([&](auto* count, auto* out) {
        return get_devices(instance.handle, count, out);
    });
    for (std::size_t i = 0; i < devices.size(); ++i) {
        const auto device = devices[i];
        VkPhysicalDeviceIDProperties id{};
        id.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_ID_PROPERTIES;
        VkPhysicalDeviceProperties2 props{};
        props.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2;
        get_properties(device, &props.properties);
        if (props.properties.apiVersion >= VK_API_VERSION_1_1 && get_properties2) {
            props.pNext = &id;
            get_properties2(device, &props);
        }

        bool has_budget = false;
        if (props.properties.apiVersion >= VK_API_VERSION_1_1 && get_memory2 && get_extensions) {
            const auto extensions = enumerate<VkExtensionProperties>([&](auto* count, auto* out) {
                return get_extensions(device, nullptr, count, out);
            });
            has_budget = std::any_of(extensions.begin(), extensions.end(), [](const auto& ext) {
                return std::strcmp(ext.extensionName, VK_EXT_MEMORY_BUDGET_EXTENSION_NAME) == 0;
            });
        }
        VkPhysicalDeviceMemoryBudgetPropertiesEXT budget{};
        budget.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_MEMORY_BUDGET_PROPERTIES_EXT;
        VkPhysicalDeviceMemoryProperties2 mem{};
        mem.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_MEMORY_PROPERTIES_2;
        if (has_budget) {
            mem.pNext = &budget;
            get_memory2(device, &mem);
        } else {
            get_memory(device, &mem.memoryProperties);
        }
        VkDeviceSize local = 0;
        VkDeviceSize free = 0;
        for (std::uint32_t h = 0; h < mem.memoryProperties.memoryHeapCount; ++h) {
            const auto& heap = mem.memoryProperties.memoryHeaps[h];
            if (!(heap.flags & VK_MEMORY_HEAP_DEVICE_LOCAL_BIT)) continue;
            local += heap.size;
            if (has_budget && budget.heapBudget[h] > budget.heapUsage[h]) {
                free += std::min(heap.size, budget.heapBudget[h] - budget.heapUsage[h]);
            }
        }

        const auto& p = props.properties;
        if (i != 0) std::cout.put(',');
        std::cout << "{\"index\":" << i << ",\"uuid\":\"";
        write_uuid(id.deviceUUID);
        std::cout << "\",\"vendor_id\":" << p.vendorID << ",\"name\":";
        write_json_string(p.deviceName);
        std::cout << ",\"device_type\":\"" << device_type(p.deviceType)
                  << "\",\"api_version\":" << p.apiVersion << ",\"local_bytes\":" << local
                  << ",\"free_bytes\":";
        if (has_budget) std::cout << free;
        else std::cout << "null";
        std::cout.put('}');
    }
}

}  // namespace

int main() {
    std::cout.put('[');
    write_devices();
    std::cout << "]\n";
}
