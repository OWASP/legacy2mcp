import com.google.gson.*;
import java.io.*;
import java.lang.reflect.*;
import java.math.*;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.rmi.*;
import java.rmi.registry.LocateRegistry;
import java.rmi.server.*;
import java.util.*;
import java.util.concurrent.atomic.AtomicBoolean;

/** One request per process. Only the parent supplies bindings and signatures. */
public final class RmiBridge {
    private static final Gson JSON = new GsonBuilder().serializeNulls().create();
    private static final Set<Class<?>> VALUES = Set.of(
        Boolean.class, Byte.class, Short.class, Integer.class, Long.class,
        Float.class, Double.class, Character.class, String.class, BigDecimal.class, BigInteger.class);
    private static final Set<Class<?>> allowed = new HashSet<>();
    private static final AtomicBoolean rejected = new AtomicBoolean();
    private static Class<?> api;
    private static volatile boolean lookingUp;

    private static Class<?> load(String name) throws ClassNotFoundException {
        return Class.forName(name, false, ClassLoader.getSystemClassLoader());
    }

    private static Class<?> parameter(String name) throws ClassNotFoundException {
        if (name.endsWith("[]")) {
            return parameter(name.substring(0, name.length() - 2)).arrayType();
        }
        return switch (name) {
            case "int" -> int.class;
            case "long" -> long.class;
            case "short" -> short.class;
            case "byte" -> byte.class;
            case "boolean" -> boolean.class;
            case "char" -> char.class;
            case "double" -> double.class;
            case "float" -> float.class;
            default -> load(name);
        };
    }

    private static Map<String, Object> closed(Map<String, Object> fields) {
        return Map.of("type", "object", "properties", fields,
                      "required", fields.keySet(), "additionalProperties", false);
    }

    private static Class<?> element(Type type) {
        if (type instanceof ParameterizedType p && p.getRawType() == List.class
                && p.getActualTypeArguments()[0] instanceof Class<?> item) {
            return item;
        }
        if (type instanceof Class<?> c && c.isArray()) return c.getComponentType();
        throw new IllegalArgumentException();
    }

    // Only classes reached through this exact signature enter the call filter.
    private static Map<String, Object> schema(Type type, Set<String> dtos, int depth) {
        if (depth > 8) throw new IllegalArgumentException();
        if (type instanceof ParameterizedType || type instanceof Class<?> c && c.isArray()) {
            Class<?> item = element(type);
            if (type instanceof ParameterizedType) {
                allowed.add(ArrayList.class);
                allowed.add(Object[].class); // ArrayList.readObject capacity check
            } else {
                allowed.add((Class<?>) type);
            }
            return Map.of("type", "array", "items", schema(item, dtos, depth + 1), "maxItems", 10000);
        }
        Class<?> cls = (Class<?>) type;
        if (cls == void.class) return Map.of("type", "null");
        if (cls.isEnum()) {
            allowed.add(cls);
            allowed.add(Enum.class);
            return Map.of("type", "string", "enum",
                Arrays.stream(cls.getEnumConstants()).map(v -> ((Enum<?>) v).name()).toList());
        }
        if (cls.isPrimitive() || VALUES.contains(cls)) {
            allowed.add(cls);
            if (Number.class.isAssignableFrom(cls)) allowed.add(Number.class);
            if (cls == BigDecimal.class || cls == BigInteger.class) {
                allowed.add(BigInteger.class);
                allowed.add(byte[].class);
            }
            return switch (cls.getName()) {
                case "boolean", "java.lang.Boolean" -> Map.of("type", "boolean");
                case "byte", "java.lang.Byte" -> integer(Byte.MIN_VALUE, Byte.MAX_VALUE);
                case "short", "java.lang.Short" -> integer(Short.MIN_VALUE, Short.MAX_VALUE);
                case "int", "java.lang.Integer" -> integer(Integer.MIN_VALUE, Integer.MAX_VALUE);
                case "long", "java.lang.Long" -> integer(Long.MIN_VALUE, Long.MAX_VALUE);
                case "double", "java.lang.Double", "float", "java.lang.Float" -> Map.of("type", "number");
                case "char", "java.lang.Character" -> Map.of("type", "string", "minLength", 1, "maxLength", 1);
                case "java.math.BigInteger" -> Map.of("type", "string", "pattern", "^-?[0-9]+$");
                case "java.math.BigDecimal" -> Map.of("type", "string", "pattern", "^-?[0-9]+([.][0-9]+)?$");
                default -> Map.of("type", "string");
            };
        }
        if (!dtos.contains(cls.getName()) || !Serializable.class.isAssignableFrom(cls)
                || !Modifier.isFinal(cls.getModifiers()) || cls.getSuperclass() != Object.class
                || Externalizable.class.isAssignableFrom(cls) || Remote.class.isAssignableFrom(cls)) {
            throw new IllegalArgumentException();
        }
        for (Method hook : cls.getDeclaredMethods()) {
            switch (hook.getName()) {
                case "readObject", "readObjectNoData", "readResolve", "writeObject", "writeReplace" ->
                    throw new IllegalArgumentException();
            }
        }
        try {
            cls.getConstructor();
        } catch (NoSuchMethodException e) {
            throw new IllegalArgumentException();
        }
        allowed.add(cls);
        Map<String, Object> fields = new TreeMap<>();
        for (Field f : fieldsOf(cls)) {
            fields.put(f.getName(), schema(f.getGenericType(), dtos, depth + 1));
        }
        return closed(fields);
    }

    private static Map<String, Object> integer(long low, long high) {
        return Map.of("type", "integer", "minimum", low, "maximum", high);
    }

    private static List<Field> fieldsOf(Class<?> cls) {
        List<Field> fields = new ArrayList<>();
        for (Field field : cls.getDeclaredFields()) {
            int flags = field.getModifiers();
            if (Modifier.isStatic(flags)) continue;
            if (Modifier.isTransient(flags)) throw new IllegalArgumentException();
            if (!Modifier.isPublic(flags) || Modifier.isFinal(flags)) throw new IllegalArgumentException();
            fields.add(field);
        }
        return fields;
    }

    private static Method resolve(JsonObject entry) throws Exception {
        api = load(entry.get("interface").getAsString());
        if (!api.isInterface() || !Remote.class.isAssignableFrom(api)) throw new IllegalArgumentException();
        List<Class<?>> types = new ArrayList<>();
        for (JsonElement name : entry.getAsJsonArray("parameter_types")) {
            types.add(parameter(name.getAsString()));
        }
        Method method = api.getMethod(entry.get("method").getAsString(), types.toArray(Class[]::new));
        if (!Remote.class.isAssignableFrom(method.getDeclaringClass())
                || Modifier.isStatic(method.getModifiers()) || method.isDefault() || method.isSynthetic()
                || Arrays.stream(method.getExceptionTypes()).noneMatch(t -> t.isAssignableFrom(RemoteException.class))) {
            throw new IllegalArgumentException();
        }
        return method;
    }

    private static Map<String, Object> describe(Method method, Set<String> dtos) throws Exception {
        Map<String, Object> inputs = new LinkedHashMap<>();
        for (Parameter p : method.getParameters()) {
            inputs.put(p.getName(), schema(p.getParameterizedType(), dtos, 0));
        }
        return Map.of("input", closed(inputs), "output", schema(method.getGenericReturnType(), dtos, 0));
    }

    private static Object decode(JsonElement value, Type type) throws Exception {
        if (type instanceof ParameterizedType) {
            List<Object> result = new ArrayList<>();
            for (JsonElement item : value.getAsJsonArray()) result.add(decode(item, element(type)));
            return result;
        }
        Class<?> cls = (Class<?>) type;
        if (cls.isArray()) {
            JsonArray items = value.getAsJsonArray();
            Object array = Array.newInstance(cls.getComponentType(), items.size());
            for (int i = 0; i < items.size(); i++) {
                Array.set(array, i, decode(items.get(i), cls.getComponentType()));
            }
            return array;
        }
        if (cls.isEnum()) {
            for (Object constant : cls.getEnumConstants()) {
                if (((Enum<?>) constant).name().equals(value.getAsString())) return constant;
            }
            throw new IllegalArgumentException();
        }
        if (cls == BigInteger.class) return new BigInteger(value.getAsString());
        if (cls == BigDecimal.class) return new BigDecimal(value.getAsString());
        if (cls == char.class || cls == Character.class) {
            if (value.getAsString().length() != 1) throw new IllegalArgumentException();
        }
        if (cls.isPrimitive() || VALUES.contains(cls)) {
            Object scalar = JSON.fromJson(value, cls);
            if ((scalar instanceof Float f && !Float.isFinite(f))
                    || (scalar instanceof Double d && !Double.isFinite(d))) throw new IllegalArgumentException();
            return scalar;
        }
        Object dto = cls.getConstructor().newInstance();
        for (Field f : fieldsOf(cls)) {
            f.set(dto, decode(value.getAsJsonObject().get(f.getName()), f.getGenericType()));
        }
        return dto;
    }

    private static JsonElement encode(Object value, Type type) throws Exception {
        if (type == void.class) return JsonNull.INSTANCE;
        if (value == null) throw new IllegalArgumentException();
        if (type instanceof ParameterizedType || ((Class<?>) type).isArray()) {
            JsonArray result = new JsonArray();
            if (type instanceof ParameterizedType) {
                if (value.getClass() != ArrayList.class) throw new IllegalArgumentException();
                for (Object item : (List<?>) value) result.add(encode(item, element(type)));
            } else {
                if (value.getClass() != type) throw new IllegalArgumentException();
                for (int i = 0; i < Array.getLength(value); i++) {
                    result.add(encode(Array.get(value, i), element(type)));
                }
            }
            return result;
        }
        Class<?> cls = (Class<?>) type;
        if (cls.isEnum()) return new JsonPrimitive(((Enum<?>) cls.cast(value)).name());
        if (!cls.isPrimitive() && cls != value.getClass()) throw new IllegalArgumentException();
        if (value instanceof BigDecimal decimal) {
            if (Math.abs((long) decimal.scale()) > 10000) throw new IllegalArgumentException();
            return new JsonPrimitive(decimal.toPlainString());
        }
        if (value instanceof BigInteger integer) return new JsonPrimitive(integer.toString());
        if (cls.isPrimitive() || VALUES.contains(cls)) return JSON.toJsonTree(value);
        JsonObject result = new JsonObject();
        for (Field f : fieldsOf(cls)) {
            result.add(f.getName(), encode(f.get(value), f.getGenericType()));
        }
        return result;
    }

    private static ObjectInputFilter.Status filter(ObjectInputFilter.FilterInfo info) {
        Class<?> cls = info.serialClass();
        boolean withinLimits = info.depth() <= 24 && info.references() <= 20000
            && info.arrayLength() <= 10000 && info.streamBytes() <= 1048576;
        if (withinLimits) {
            if (cls == null) return ObjectInputFilter.Status.UNDECIDED;
            if (lookingUp) {
                if (cls == api || cls == Proxy.class || cls == RemoteObjectInvocationHandler.class
                        || cls == RemoteObject.class || (Proxy.isProxyClass(cls)
                        && Arrays.equals(cls.getInterfaces(), new Class<?>[]{api}))) {
                    return ObjectInputFilter.Status.ALLOWED;
                }
            } else if (allowed.contains(cls)) {
                return ObjectInputFilter.Status.ALLOWED;
            }
        }
        rejected.set(true);
        return ObjectInputFilter.Status.REJECTED;
    }

    private static void restrictConnections(String host, int registry, int service) throws IOException {
        // A registry stub can advertise a different endpoint. Restrict both
        // stages, including distributed garbage collection traffic.
        InetAddress address = InetAddress.getByName(host);
        RMISocketFactory.setSocketFactory(new RMISocketFactory() {
            public Socket createSocket(String target, int port) throws IOException {
                if (!host.equalsIgnoreCase(target) || (port != registry && port != service)) {
                    throw new IOException();
                }
                return new Socket(address, port);
            }
            public ServerSocket createServerSocket(int port) throws IOException {
                throw new IOException();
            }
        });
    }

    private static String phase = "signature";

    private static Object run(JsonObject request) throws Exception {
        Set<String> dtos = new HashSet<>();
        for (JsonElement dto : request.getAsJsonArray("dtos")) dtos.add(dto.getAsString());
        JsonArray entries = request.getAsJsonArray("methods");
        Map<String, Object> schemas = new LinkedHashMap<>();
        if (request.get("arguments").isJsonNull()) {
            for (JsonElement item : entries) {
                JsonObject entry = item.getAsJsonObject();
                schemas.put(entry.get("tool").getAsString(), describe(resolve(entry), dtos));
            }
            return schemas;
        }

        if (entries.size() != 1) throw new IllegalArgumentException();
        JsonObject entry = entries.get(0).getAsJsonObject();
        Method method = resolve(entry);
        describe(method, dtos);
        JsonObject args = request.getAsJsonObject("arguments");
        Parameter[] params = method.getParameters();
        Object[] values = new Object[params.length];
        for (int i = 0; i < params.length; i++) {
            values[i] = decode(args.get(params[i].getName()), params[i].getParameterizedType());
        }

        phase = "lookup";
        String host = request.get("host").getAsString();
        int port = request.get("registryPort").getAsInt();
        lookingUp = true;
        restrictConnections(host, port, request.get("servicePort").getAsInt());
        Remote stub = LocateRegistry.getRegistry(host, port).lookup(entry.get("binding").getAsString());
        if (!api.isInstance(stub) || !Proxy.isProxyClass(stub.getClass())
                || Proxy.getInvocationHandler(stub).getClass() != RemoteObjectInvocationHandler.class) {
            throw new IllegalArgumentException();
        }
        lookingUp = false;
        phase = "call";
        Object result = method.invoke(stub, values);
        if (rejected.get()) throw new InvalidClassException("Rejected RMI data");
        return encode(result, method.getGenericReturnType());
    }

    public static void main(String[] args) {
        PrintStream protocol = System.out;
        System.setOut(System.err);
        try {
            ObjectInputFilter.Config.setSerialFilter(RmiBridge::filter);
            BufferedReader reader = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
            JsonObject request = JsonParser.parseString(reader.readLine()).getAsJsonObject();
            JsonObject reply = new JsonObject();
            reply.add("result", JSON.toJsonTree(run(request)));
            String output = JSON.toJson(reply);
            if (output.length() > 1048576) throw new IOException();
            protocol.println(output);
        } catch (Throwable failure) {
            protocol.println(JSON.toJson(Map.of("error", rejected.get() ? "filter" : phase)));
        }
    }
}
