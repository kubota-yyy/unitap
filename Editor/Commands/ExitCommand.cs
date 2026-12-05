using UnityEditor;

namespace Unitap.Commands
{
    // `unitap quit` asks the Editor itself first. Unity on macOS ignored the AppleEvent quit, so every quit waited
    // for its timeout and ended in SIGTERM (2026-12-05: 300+ quits, ~61 s each). The exit runs a few updates later,
    // after this answer has gone out; EditorApplication.update also runs while the Editor is in the background.
    public sealed class ExitCommand : IUnitapCommand
    {
        public object Execute(UnitapRequest request)
        {
            var ticks = 0;
            EditorApplication.CallbackFunction tick = null;
            tick = () =>
            {
                if (++ticks < 3) return;
                EditorApplication.update -= tick;
                EditorApplication.Exit(0);
            };
            EditorApplication.update += tick;
            return new { exiting = true, playing = EditorApplication.isPlaying };
        }
    }
}
