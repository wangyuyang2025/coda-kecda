"""Windows 没有 flock，用首字节互斥锁串行化读写。"""
import os

if os.name != 'nt':
    from fcntl import flock, LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN
else:
    import msvcrt
    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    def flock(fd, mode):
        start = os.lseek(fd,0,os.SEEK_CUR)
        try:
            os.lseek(fd,0,os.SEEK_SET)
            flag = msvcrt.LK_UNLCK if mode==LOCK_UN else (msvcrt.LK_NBLCK if mode & LOCK_NB else msvcrt.LK_LOCK)
            msvcrt.locking(fd,flag,1)
        except PermissionError as e:
            raise BlockingIOError('文件正在使用') from e
        finally:
            os.lseek(fd,start,os.SEEK_SET)
