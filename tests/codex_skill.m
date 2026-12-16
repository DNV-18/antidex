// Compile with -Imac -fobjc-arc -framework Foundation tests/codex_skill.m mac/CodexSkill.m.
#import "CodexSkill.h"
#include <assert.h>

int main(void) {
    @autoreleasepool {
        NSFileManager *fm = NSFileManager.defaultManager;
        NSString *domain = NSUUID.UUID.UUIDString;
        NSUserDefaults *defaults = [[NSUserDefaults alloc] initWithSuiteName:domain];
        NSURL *home = [fm.temporaryDirectory URLByAppendingPathComponent:domain isDirectory:YES];
        assert([fm createDirectoryAtURL:home withIntermediateDirectories:YES attributes:nil error:nil]);
        NSURL *source = [home URLByAppendingPathComponent:@"source.md"];
        NSURL *file = [home URLByAppendingPathComponent:@".gemini/config/skills/codex-use/SKILL.md"];
        NSURL *folder = file.URLByDeletingLastPathComponent;
        NSData *v1 = [@"first version" dataUsingEncoding:NSUTF8StringEncoding];
        NSData *v2 = [@"new version" dataUsingEncoding:NSUTF8StringEncoding];
        NSData *other = [@"local changes" dataUsingEncoding:NSUTF8StringEncoding];
        CodexSkill *(^load)(void) = ^{
            return [[CodexSkill alloc] initWithHome:home source:source defaults:defaults];
        };
        assert([load().status isEqual:@"unavailable"]);
        assert([v1 writeToURL:source atomically:YES]);
        CodexSkill *skill = load();
        assert([skill.status isEqual:@"missing"] && ![fm fileExistsAtPath:folder.path]);
        assert(![skill install] && [skill.status isEqual:@"installed"]);
        assert([[NSData dataWithContentsOfURL:file] isEqual:v1]);
        assert([v2 writeToURL:source atomically:YES]);
        skill = load();
        assert([skill.status isEqual:@"update"]);
        assert(![skill install] && [skill.status isEqual:@"installed"]);
        assert([[NSData dataWithContentsOfURL:file] isEqual:v2]);

        // A user edit made after the UI was rendered must win over both actions.
        assert([other writeToURL:file atomically:YES]);
        assert([skill install] && [skill uninstall] && [skill.status isEqual:@"modified"]);
        assert([[NSData dataWithContentsOfURL:file] isEqual:other]);
        NSURL *extra = [folder URLByAppendingPathComponent:@"notes.txt"];
        assert([other writeToURL:extra atomically:YES]);
        assert([v2 writeToURL:file atomically:YES]);
        assert(![skill uninstall] && [skill.status isEqual:@"missing"]);
        assert([[NSData dataWithContentsOfURL:extra] isEqual:other]);
        assert([fm removeItemAtURL:extra error:nil]);

        // A manually installed identical copy is recognized. A different one is preserved.
        assert([v1 writeToURL:file atomically:YES] && [skill.status isEqual:@"modified"]);
        assert([v2 writeToURL:file atomically:YES] && [skill.status isEqual:@"installed"]);
        assert(![skill uninstall] && ![fm fileExistsAtPath:folder.path]);
        assert([fm createSymbolicLinkAtURL:folder withDestinationURL:home error:nil]);
        assert([skill install] && [skill uninstall]);
        assert(![fm fileExistsAtPath:[home URLByAppendingPathComponent:@"SKILL.md"].path]);
        assert([fm removeItemAtURL:folder error:nil]);
        assert([fm createDirectoryAtURL:folder withIntermediateDirectories:NO attributes:nil error:nil]);
        assert([fm createSymbolicLinkAtURL:file withDestinationURL:source error:nil]);
        assert([skill install] && [skill uninstall]);
        assert([[NSData dataWithContentsOfURL:source] isEqual:v2]);
        [defaults removePersistentDomainForName:domain];
        assert([fm removeItemAtURL:home error:nil]);
    }
    return 0;
}
