import java.nio.file.Path;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Map;
import jdk.jfr.consumer.RecordedEvent;
import jdk.jfr.consumer.RecordingFile;

class SummarizeJfr {
    private static String quoted(String value) {
        return "\"" + value.replace("\\", "\\\\").replace("\"", "\\\"")
                .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + "\"";
    }

    public static void main(String[] arguments) throws Exception {
        System.out.println("[");
        boolean firstFile = true;
        for (String argument : arguments) {
            Map<String, long[]> compilers = new LinkedHashMap<>();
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
            System.out.print("}}");
        }
        System.out.println("\n]");
    }
}
