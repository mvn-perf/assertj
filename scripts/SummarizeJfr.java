import java.nio.file.Path;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import jdk.jfr.consumer.RecordedEvent;
import jdk.jfr.consumer.RecordingFile;

class SummarizeJfr {
    private record Boundary(Instant time, String thread, int change) {}

    private static int maximumConcurrentThreads(List<Boundary> boundaries) {
        boundaries.sort(Comparator.comparing(Boundary::time).thenComparingInt(Boundary::change));
        Map<String, Integer> active = new LinkedHashMap<>();
        int maximum = 0;
        for (Boundary boundary : boundaries) {
            int depth = active.getOrDefault(boundary.thread(), 0) + boundary.change();
            if (depth == 0) {
                active.remove(boundary.thread());
            } else {
                active.put(boundary.thread(), depth);
            }
            maximum = Math.max(maximum, active.size());
        }
        return maximum;
    }

    private static String quoted(String value) {
        return "\"" + value.replace("\\", "\\\\").replace("\"", "\\\"")
                .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + "\"";
    }

    public static void main(String[] arguments) throws Exception {
        System.out.println("[");
        boolean firstFile = true;
        for (String argument : arguments) {
            Map<String, long[]> compilers = new LinkedHashMap<>();
            Map<String, Long> testThreads = new TreeMap<>();
            Map<String, Long> collectors = new TreeMap<>();
            List<Boundary> testBoundaries = new ArrayList<>();
            long testEvents = 0;
            String jvmArguments = "";
            String jvmFlags = "";
            long compilerStatisticsNanos = 0;
            long compilerStatisticsCount = 0;
            try (RecordingFile file = new RecordingFile(Path.of(argument))) {
                while (file.hasMoreEvents()) {
                    RecordedEvent event = file.readEvent();
                    switch (event.getEventType().getName()) {
                        case "jdk.Compilation" -> {
                            String compiler = event.getInt("compileLevel") >= 4 ? "C2" : "C1";
                            long[] values = compilers.computeIfAbsent(compiler, key -> new long[2]);
                            values[0]++;
                            values[1] += event.getDuration().toNanos();
                        }
                        case "jdk.JVMInformation" -> {
                            jvmArguments = String.valueOf(event.getString("jvmArguments"));
                            jvmFlags = String.valueOf(event.getString("jvmFlags"));
                        }
                        case "jdk.CompilerStatistics" -> {
                            Duration total = event.getDuration("totalTimeSpent");
                            compilerStatisticsNanos = Math.max(compilerStatisticsNanos, total.toNanos());
                            compilerStatisticsCount = Math.max(compilerStatisticsCount, event.getLong("compileCount"));
                        }
                        case "io.github.mvnperf.mvnlens.TestMethodEvent" -> {
                            String thread = String.valueOf(event.getString("threadName"));
                            testThreads.merge(thread, 1L, Long::sum);
                            testEvents++;
                            if (!event.getDuration().isZero()) {
                                testBoundaries.add(new Boundary(event.getStartTime(), thread, 1));
                                testBoundaries.add(new Boundary(event.getEndTime(), thread, -1));
                            }
                        }
                        case "jdk.GarbageCollection" ->
                            collectors.merge(event.getString("name"), 1L, Long::sum);
                        default -> {}
                    }
                }
            }
            if (!firstFile) System.out.println(",");
            firstFile = false;
            System.out.print("{\"path\":" + quoted(argument)
                    + ",\"jvmArguments\":" + quoted(jvmArguments)
                    + ",\"jvmFlags\":" + quoted(jvmFlags)
                    + ",\"compilerStatisticsTotalNanos\":" + compilerStatisticsNanos
                    + ",\"compilerStatisticsCompileCount\":" + compilerStatisticsCount
                    + ",\"compilers\":{");
            boolean firstCompiler = true;
            for (Map.Entry<String, long[]> entry : compilers.entrySet()) {
                if (!firstCompiler) System.out.print(",");
                firstCompiler = false;
                System.out.print(quoted(entry.getKey()) + ":{\"count\":" + entry.getValue()[0]
                        + ",\"durationNanos\":" + entry.getValue()[1] + "}");
            }
            System.out.print("},\"testEvents\":" + testEvents
                    + ",\"maximumConcurrentTestThreads\":" + maximumConcurrentThreads(testBoundaries)
                    + ",\"testThreads\":{");
            boolean firstThread = true;
            for (Map.Entry<String, Long> entry : testThreads.entrySet()) {
                if (!firstThread) System.out.print(",");
                firstThread = false;
                System.out.print(quoted(entry.getKey()) + ":" + entry.getValue());
            }
            System.out.print("},\"gcCollectors\":{");
            boolean firstCollector = true;
            for (Map.Entry<String, Long> entry : collectors.entrySet()) {
                if (!firstCollector) System.out.print(",");
                firstCollector = false;
                System.out.print(quoted(entry.getKey()) + ":" + entry.getValue());
            }
            System.out.print("}}");
        }
        System.out.println("\n]");
    }
}
