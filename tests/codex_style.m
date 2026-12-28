#import "CodexStyle.h"
#include <assert.h>
#include <sys/stat.h>

static void writeText(NSURL *url, NSString *text) {
    assert([text writeToURL:url atomically:YES encoding:NSUTF8StringEncoding error:nil]);
}

static NSString *readText(NSURL *url) {
    return [NSString stringWithContentsOfURL:url encoding:NSUTF8StringEncoding error:nil];
}

int main(void) {
    @autoreleasepool {
        NSFileManager *files = NSFileManager.defaultManager;
        NSString *domain = NSUUID.UUID.UUIDString;
        NSUserDefaults *defaults = [[NSUserDefaults alloc] initWithSuiteName:domain];
        NSURL *root = [files.temporaryDirectory URLByAppendingPathComponent:domain isDirectory:YES];
        assert([files createDirectoryAtURL:root withIntermediateDirectories:NO attributes:nil error:nil]);
        NSURL *directory = [root URLByAppendingPathComponent:@"custom" isDirectory:YES];
        NSURL *source = [root URLByAppendingPathComponent:@"style.md"];
        NSURL *base = [directory URLByAppendingPathComponent:@"AGENTS.md"];
        NSURL *override = [directory URLByAppendingPathComponent:@"AGENTS.override.md"];
        CodexStyle *(^load)(void) = ^{
            return [[CodexStyle alloc] initWithDirectory:directory source:source defaults:defaults];
        };
        assert([load().state[@"status"] isEqual:@"unavailable"]);
        NSString *original = @"## **沟通与方案讨论风格**\n\n- 旧版";
        writeText(source, original);
        CodexStyle *style = load();
        assert([style.state[@"status"] isEqual:@"missing"] && [style.state[@"content"] isEqual:original]);
        assert(![files fileExistsAtPath:directory.path]);
        assert(![style installAtPath:base.path] && [style.state[@"status"] isEqual:@"installed"]);
        NSString *block = readText(base);
        assert([block containsString:original] && [block containsString:@"<!-- antidex:communication-style:start -->"]);
        assert(![style installAtPath:base.path] && [readText(base) isEqual:block]);
        assert(![style uninstallAtPath:base.path] && !readText(base).length);

        writeText(override, @" \n");
        for (NSString *other in @[@"原有规则", @"已有\n\n", @"\uFEFF# 原文\r\n\r\n保留\r\n"]) {
            writeText(base, other);
            NSData *before = [NSData dataWithContentsOfURL:base];
            assert(chmod(base.fileSystemRepresentation, 0600) == 0);
            assert(![style installAtPath:base.path]);
            struct stat info;
            assert(!stat(base.fileSystemRepresentation, &info) && (info.st_mode & 0777) == 0600);
            assert(![style uninstallAtPath:base.path]);
            assert([[NSData dataWithContentsOfURL:base] isEqual:before]);
        }

        writeText(override, @"自己的规则\n");
        assert([style.state[@"path"] isEqual:override.path]);
        assert([style installAtPath:base.path] && [readText(override) isEqual:@"自己的规则\n"]);
        NSData *before = [NSData dataWithContentsOfURL:base];
        assert(![style installAtPath:override.path]);
        NSString *installed = readText(override);
        writeText(override, [installed stringByAppendingString:@"其他新指令\n"]);
        writeText(source, @"## **沟通与方案讨论风格**\n\n- 新版");
        style = load();
        assert([style.state[@"status"] isEqual:@"update"]);
        assert(![style installAtPath:override.path] && [style.state[@"status"] isEqual:@"installed"]);
        assert([readText(override) containsString:@"新版"] && ![readText(override) containsString:@"旧版"]);
        assert(![style uninstallAtPath:override.path]);
        assert([readText(override) isEqual:@"自己的规则\n其他新指令\n"]);
        assert([[NSData dataWithContentsOfURL:base] isEqual:before]);

        assert(![style installAtPath:override.path]);
        installed = readText(override);
        for (NSString *changed in @[
            [installed stringByReplacingOccurrencesOfString:@"新版" withString:@"手动调整"],
            [installed stringByAppendingString:installed],
            [installed stringByReplacingOccurrencesOfString:@"style:end" withString:@"style:bad"],
            @"## 沟通与方案讨论风格\n\n用户自定义",
            original
        ]) {
            writeText(override, changed);
            assert([style installAtPath:override.path] && [style uninstallAtPath:override.path]);
            assert([style.state[@"status"] isEqual:@"modified"] && [readText(override) isEqual:changed]);
        }
        assert([[NSData dataWithBytes:"\xff" length:1] writeToURL:override atomically:YES]);
        assert([style.state[@"status"] isEqual:@"unavailable"] && [style installAtPath:base.path]);
        assert([files removeItemAtURL:override error:nil]);
        assert([files createSymbolicLinkAtURL:override withDestinationURL:base error:nil]);
        assert([style.state[@"status"] isEqual:@"unavailable"] && [style installAtPath:override.path]);
        assert([[NSData dataWithContentsOfURL:base] isEqual:before]);
        [defaults removePersistentDomainForName:domain];
        assert([files removeItemAtURL:root error:nil]);
    }
    return 0;
}
